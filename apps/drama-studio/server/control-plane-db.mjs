import { createHash } from 'node:crypto'
import { chmodSync, mkdirSync } from 'node:fs'
import { readFile, stat } from 'node:fs/promises'
import path from 'node:path'
import { DatabaseSync } from 'node:sqlite'

const sha256 = text => createHash('sha256').update(text).digest('hex')

function chmodBestEffort(filePath, mode) {
  try {
    chmodSync(filePath, mode)
  } catch (error) {
    if (error?.code !== 'ENOENT') throw error
  }
}

/**
 * 打开单个领域专属的控制面本地 SQLite 数据库：
 * 1. 强制开启 WAL 与 synchronous=FULL（断电防丢稿红线，绝不降级为 NORMAL）；
 * 2. 配置 busy_timeout=5000ms 与 0600 私有权限；
 * 3. 提供原子 BEGIN IMMEDIATE 事务与幂等旧 JSON 一次性迁移辅助。
 */
export function openControlPlaneDb(dbPath, { mode = 0o600 } = {}) {
  mkdirSync(path.dirname(dbPath), { recursive: true, mode: 0o700 })
  const db = new DatabaseSync(dbPath)
  let closed = false
  let auxFilesSecured = false
  try {
    db.exec('PRAGMA journal_mode = WAL;')
    db.exec('PRAGMA synchronous = FULL;')
    db.exec('PRAGMA busy_timeout = 5000;')
    db.exec('PRAGMA foreign_keys = ON;')

    const journalRow = db.prepare('PRAGMA journal_mode;').get()
    const syncRow = db.prepare('PRAGMA synchronous;').get()
    const journalMode = String(journalRow?.journal_mode ?? '').toLowerCase()
    const synchronous = Number(syncRow?.synchronous ?? -1)
    if (journalMode !== 'wal' || synchronous !== 2) {
      throw new Error(`控制面数据库耐久参数不符合红线要求：journal_mode=${journalMode}, synchronous=${synchronous}`)
    }

    db.exec(`
      CREATE TABLE IF NOT EXISTS control_plane_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
      );
    `)
    chmodBestEffort(dbPath, mode)
    chmodBestEffort(`${dbPath}-wal`, mode)
    chmodBestEffort(`${dbPath}-shm`, mode)
  } catch (error) {
    try { db.close() } catch { /* 忽略打开失败后的关闭异常 */ }
    throw error
  }

  const getMetaStmt = db.prepare('SELECT value FROM control_plane_meta WHERE key = ?')
  const setMetaStmt = db.prepare(`
    INSERT INTO control_plane_meta (key, value) VALUES (?, ?)
    ON CONFLICT(key) DO UPDATE SET value = excluded.value
  `)

  const wrapper = {
    db,
    path: dbPath,
    get closed() {
      return closed
    },
    pragmas() {
      const journalRow = db.prepare('PRAGMA journal_mode;').get()
      const syncRow = db.prepare('PRAGMA synchronous;').get()
      const busyRow = db.prepare('PRAGMA busy_timeout;').get()
      return {
        journal_mode: String(journalRow?.journal_mode ?? '').toLowerCase(),
        synchronous: Number(syncRow?.synchronous ?? -1),
        busy_timeout: Number(busyRow?.timeout ?? busyRow?.busy_timeout ?? -1)
      }
    },
    getMeta(key) {
      const row = getMetaStmt.get(key)
      return row ? String(row.value) : null
    },
    setMeta(key, value) {
      setMetaStmt.run(key, String(value))
    },
    /** 在 IMMEDIATE 写事务中执行同步 SQLite 变更，保证单行/多行提交原子性与断电一致。 */
    transaction(fn) {
      db.exec('BEGIN IMMEDIATE')
      try {
        const result = fn(db)
        db.exec('COMMIT')
        if (!auxFilesSecured) {
          chmodBestEffort(`${dbPath}-wal`, mode)
          chmodBestEffort(`${dbPath}-shm`, mode)
          auxFilesSecured = true
        }
        return result
      } catch (error) {
        try { db.exec('ROLLBACK') } catch { /* 事务已回滚时忽略 */ }
        throw error
      }
    },
    /**
     * 判断遗留 JSON 文件是否需要一次性迁移：
     * 一旦存在永久迁移标记 `${metaKey}:migrated = '1'`（或历史 `:sha256` 审计记录），无条件返回 `{ needed: false }`，
     * 永不再回读磁盘上的旧 JSON 覆盖 SQLite 生产数据。
     */
    async shouldMigrateLegacyJson(jsonPath, metaKey) {
      if (wrapper.getMeta(`${metaKey}:migrated`) === '1' || wrapper.getMeta(`${metaKey}:sha256`) !== null) {
        if (wrapper.getMeta(`${metaKey}:migrated`) !== '1') {
          wrapper.transaction(() => wrapper.setMeta(`${metaKey}:migrated`, '1'))
        }
        return { needed: false }
      }
      let info
      try {
        info = await stat(jsonPath)
      } catch (error) {
        if (error?.code === 'ENOENT') return { needed: false }
        throw error
      }
      if (!info.isFile()) return { needed: false }
      const statSig = `${info.size}:${Math.trunc(info.mtimeMs)}`
      const raw = await readFile(jsonPath, 'utf8')
      const digest = sha256(raw)
      return { needed: true, raw, statSig, sha256: digest }
    },
    markLegacyJsonMigrated(metaKey, migration) {
      if (!migration?.needed) return
      wrapper.setMeta(`${metaKey}:migrated`, '1')
      wrapper.setMeta(`${metaKey}:stat`, migration.statSig)
      wrapper.setMeta(`${metaKey}:sha256`, migration.sha256)
    },
    close() {
      if (closed) return
      closed = true
      try {
        // 仅允许 PASSIVE checkpoint，严禁在潜在并发句柄场景使用 TRUNCATE。
        db.exec('PRAGMA wal_checkpoint(PASSIVE);')
      } catch { /* 关闭阶段忽略非致命 checkpoint 竞争 */ }
      try {
        db.close()
      } catch { /* 已关闭时忽略 */ }
    }
  }
  return wrapper
}
