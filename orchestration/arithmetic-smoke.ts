// Fresh smoke run. Only this synthetic arithmetic prompt goes to Tirion.
import {createEventWorkflow,workflowEvent} from '@future-agi/omega-core'
import {blue} from './blue'
import {generate,run} from './sandbox'
import assert from 'node:assert/strict'

async function smoke(){
  const flow=createEventWorkflow({name:'ArithmeticSmoke'})
  const [start,repair,done]=['Start','Repair','Done'].map(name=>workflowEvent({name}))
  const source='def add(a, b):\n    return a - b\n'
  const tests=generate('add',[{args:[3,2],expected:5},{args:[-4,3],expected:-1}])
  flow.handle([start!],async()=>{
    assert.equal((await run(source,tests)).kind,'behavioral_failure')
    console.log('Original failure reproduced')
    return repair!.with()
  })
  flow.handle([repair!],async()=>{
    const result=await blue({source,requirements:'Replace subtraction with addition. Return a + b.'},true)
    assert.equal(result.provider,'tirion-build')
    assert.equal((await run(result.source,tests,'add')).kind,'passed')
    console.log('Verified Tirion repair in Docker')
    return done!.with()
  })
  await flow.run(start!.with(),{until:done!})
}
smoke().catch(error=>{
  const reason=String(error.cause ?? error)
  const counts=reason.match(/Unverified Tirion build: steps=(?:unknown|[0-9]+)(?: [a-z]+=(?:unknown|[0-9]+)){4}/)
  console.error(counts?.[0] ?? ['Unverified Tirion build','Tirion process failed','Unchanged build','Invalid build output'].find(m=>reason.includes(m)) ?? 'Arithmetic workflow failed')
  process.exitCode=1
})
