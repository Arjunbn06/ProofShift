import {pipeline} from './workflow'
import {readFileSync,mkdtempSync,mkdirSync} from 'node:fs'
import assert from 'node:assert/strict'
import {generate,run} from './sandbox'
mkdirSync('logs',{recursive:true})
const root=mkdtempSync('logs/benchmark-')
const job=JSON.parse(readFileSync('orchestration/checkout.json','utf8'))
const test={args:[100,-2],raises:'ValueError'}
const correct={test,source:job.reference}
const start=Date.now()
await assert.rejects(pipeline(job,'fixture',root,correct,'evidence'),e=>String((e as Error).cause).includes('Simulated interruption'))
const resumed=await pipeline(job,'fixture',root,correct)
assert.equal(resumed.verification?.accepted,true)
const partial=await pipeline(job,'fixture',root,{test,source:job.reference.replace('quantity < 0','quantity == -2')})
assert.equal(partial.verification?.hiddenTestsPassed,false)
assert.equal(partial.verification?.accepted,false)
const wrong=await pipeline(job,'fixture',root,{test:{args:[2,3],expected:99},source:job.reference})
assert.equal(wrong.evidence?.failureReproduced,false)
assert.equal(wrong.repair,undefined)
const clean=await pipeline(job,'fixture',root,{test:{args:[2,3],expected:6},source:job.reference})
assert.equal(clean.reason,'Unconfirmed evidence')
assert.equal(clean.checks.original?.kind,'passed')
const suite=generate('checkout',[test])
assert.equal((await run('def broken(',suite)).kind,'invalid_test')
assert.equal((await run('while True: pass',suite)).kind,'timeout')
console.log({fixtureScenarios:4,accepted:1,rejected:3,recovery:true,invalidAndTimeout:true,ms:Date.now()-start})
