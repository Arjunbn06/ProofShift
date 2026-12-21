import {expect, test} from 'vitest'
import {verifyBuild} from '../integrations/tirion'

test('plain assistant content and denied tool calls cannot attest a repair',()=>{
  const result={session_id:'test',exit_code:0,model_steps:1,outcome:{status:'completed'},
    final_text:'{"name":"write_file"}',tools:{calls:0,successes:0,errors:0,denials:0}}
  expect(()=>verifyBuild(result)).toThrow()
  result.tools.calls=1
  result.tools.denials=1
  expect(()=>verifyBuild(result)).toThrow()
})
