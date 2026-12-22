import {afterEach, expect, it, vi} from 'vitest'
import {mkdtempSync,rmSync,readFileSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {pipeline} from '../orchestration/workflow'
import {run} from '../orchestration/sandbox'
import {askLLM} from '../integrations/ollama'
import {blue} from '../orchestration/blue'

vi.mock('../orchestration/sandbox',async importOriginal=>({
  ...await importOriginal<typeof import('../orchestration/sandbox')>(),run:vi.fn()
}))
const job=JSON.parse(readFileSync('orchestration/checkout.json','utf8'))
const fixture={test:{args:[1,-1],raises:'ValueError'},source:job.reference}
const passed={kind:'passed',code:0,output:'OK'}
const failed={kind:'behavioral_failure',code:1,output:'AssertionError'}
const roots:string[]=[]
function temporary(){
  const root=mkdtempSync(join(tmpdir(),'proofshift-test-'))
  roots.push(root)
  return root
}
afterEach(()=>{
  for(const root of roots.splice(0)) rmSync(root,{recursive:true,force:true})
  vi.resetAllMocks()
  vi.unstubAllGlobals()
})
it('resumes after evidence without rerunning baseline checks',async()=>{
  const root=temporary()
  vi.mocked(run).mockResolvedValue(passed).mockResolvedValueOnce(failed)
  await expect(pipeline(job,'fixture',root,fixture,'evidence')).rejects.toThrow()
  expect(run).toHaveBeenCalledTimes(5)
  const result=await pipeline(job,'fixture',root,fixture)
  expect(result.verification?.accepted).toBe(true)
  expect(run).toHaveBeenCalledTimes(9)
  await pipeline(job,'fixture',root,fixture)
  expect(run).toHaveBeenCalledTimes(9)
})
it('stops before repair on a passing original',async()=>{
  vi.mocked(run).mockResolvedValue(passed)
  const state=await pipeline(job,'fixture',temporary(),fixture)
  expect(state.reason).toBe('Unconfirmed evidence')
  expect(state.repair).toBeUndefined()
})
it('rejects a hidden regression even when the reproducer passes',async()=>{
  vi.mocked(run).mockImplementation(async(source,suite)=>source.endsWith('# candidate') && suite.includes('3.5')?failed:passed)
  vi.mocked(run).mockResolvedValueOnce(failed)
  const state=await pipeline(job,'fixture',temporary(),{...fixture,source:fixture.source+'# candidate'})
  expect(state.verification?.accepted).toBe(false)
  expect(state.verification?.hiddenTestsPassed).toBe(false)
})
it('refuses to count infrastructure errors as evidence',async()=>{
  vi.mocked(run).mockResolvedValue({...failed,kind:'timeout'})
  await expect(pipeline(job,'fixture',temporary(),fixture)).rejects.toThrow()
})
it('requires an intact model response before using a candidate',async()=>{
  const fetch=vi.fn()
  vi.stubGlobal('fetch',fetch)
  for(const response of [{ok:false,status:503},{ok:true,json:async()=>({done_reason:'length'})},
    {ok:true,json:async()=>({message:{content:' '}})}]){
    fetch.mockResolvedValueOnce(response)
    await expect(askLLM('contract','data')).rejects.toThrow()
  }
  fetch.mockResolvedValueOnce({ok:true,json:async()=>({message:{content:JSON.stringify({source:job.reference})}})})
  expect(await blue({source:'original'},false)).toEqual({source:job.reference,provider:'ollama'})
  expect(JSON.parse(fetch.mock.calls.at(-1)![1].body).format).toBe('json')
})
