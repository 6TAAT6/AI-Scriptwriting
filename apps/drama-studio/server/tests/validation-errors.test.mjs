import {test} from 'node:test'
import assert from 'node:assert/strict'
import {createInferenceBroker} from '../inference-broker.mjs'
import {upstreamFailure, inferenceDiagnostic} from '../inference-errors.mjs'

test('本地校验错误有专用代码，诊断不得包含请求正文或模型凭据',async t=>{
  const rows=[]
  const broker=await createInferenceBroker({baseUrl:'https://unused.invalid/v1',apiKey:'parent-secret-canary',
    models:['allowed'],defaultModel:'allowed',apiMode:'chat_completions',onDiagnostic:row=>rows.push(row)})
  t.after(()=>broker.close())
  const scope=broker.scope('fixture-profile')
  for(const [body,status,code] of [
    [{model:'not-allowed',messages:[{role:'user',content:'private-prompt-canary'}]},403,'model_not_allowed'],
    [{model:'allowed',messages:[],unsupported:'private-prompt-canary'},400,'request_invalid']]){
    const response=await fetch(scope.base_url+'/chat/completions',{method:'POST',headers:{Authorization:'Bearer '+scope.token,'Content-Type':'application/json'},body:JSON.stringify(body)})
    assert.equal(response.status,status);assert.equal((await response.json()).error.code,code)
  }
  assert.equal(rows.length,2)
  assert.ok(rows.every(row=>row.event==='studio.inference.rejected'&&row.phase==='validation'))
  for(const secret of ['parent-secret-canary','private-prompt-canary',scope.token])assert.ok(!JSON.stringify(rows).includes(secret))
})

test('上游 Gemini 轮次与思考签名 400 归入低基数安全诊断枚举且不泄露原文',()=>{
  for(const errBody of [
    {error:{message:'Please ensure that function call turn comes immediately after a user turn or after a function response turn. canary-text'}},
    {error:{code:'invalid_request_error',type:'invalid_request_error',message:'Please ensure that function call turn must come immediately after a user turn or after a function response turn. canary-text'}},
  ]){
    const turnErr=upstreamFailure(400,errBody)
    assert.equal(turnErr.code,'provider_request_rejected')
    assert.equal(turnErr.upstreamCode,'invalid_turn_order')
    const turnDiag=inferenceDiagnostic(turnErr,{model:'gemini-4-hydrogen'})
    assert.equal(turnDiag.upstreamCode,'invalid_turn_order')
    assert.ok(!JSON.stringify(turnDiag).includes('canary-text'))
  }

  for(const errBody of [
    {error:{message:'Function call is missing a thought_signature in functionCall parts. secret-canary'}},
    {error:{code:'invalid_request_error',type:'invalid_request_error',message:'Missing thought signature for functionCall. secret-canary'}},
  ]){
    const sigErr=upstreamFailure(400,errBody)
    assert.equal(sigErr.code,'provider_request_rejected')
    assert.equal(sigErr.upstreamCode,'thought_signature_required')
    const sigDiag=inferenceDiagnostic(sigErr,{model:'gemini-4-hydrogen'})
    assert.equal(sigDiag.upstreamCode,'thought_signature_required')
    assert.ok(!JSON.stringify(sigDiag).includes('secret-canary'))
  }
})
