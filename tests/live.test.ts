import {it,expect,vi,afterEach,beforeEach} from 'vitest'
import {execFileSync} from 'node:child_process'
import {askLLM} from '../integrations/ollama'
import {blue} from '../orchestration/blue'
vi.mock('node:child_process',async original=>({...await original<typeof import('node:child_process')>(),execFileSync:vi.fn()}))
vi.mock('../integrations/ollama',()=>({askLLM:vi.fn()}))
vi.mock('../orchestration/blue',()=>({blue:vi.fn()}))
const key='night/'+'a'.repeat(40)+'/0/'+'b'.repeat(24)
beforeEach(()=>{vi.stubGlobal('process',{...process,argv:['node','live.ts',key]})})
afterEach(()=>{vi.unstubAllGlobals();vi.unstubAllEnvs();vi.resetModules();vi.resetAllMocks()})

function setup(next:number){
  const actions:string[]=[]
  const state={next,task:{filePath:'/forged',taskId:'case'},example:{args:[2,3],expected:5}}
  vi.mocked(execFileSync).mockImplementation((_,args:any,opts:any)=>{
    expect(args).toEqual(['-m','backend.night','stage'])
    const {action,data,key:received}=JSON.parse(opts.input)
    expect(received).toBe(key)
    actions.push(action)
    if(action==='load') return JSON.stringify({job:{file:'sample.py',requirements:'add'},original:'def add(a,b): return a-b',state})
    if(action==='test') return JSON.stringify('assert add(2,3)==5')
    if(action==='save') Object.assign(state,data)
    if(action==='reference') return 'null'
    if(action==='check') return 'passed'
    return action==='probe'?'confirmed':'ready'
  })
  return {actions,state}
}
it('resumes from probe, records provider failure and checkpoints the patch',async()=>{
  const {actions,state}=setup(2)
  vi.mocked(blue).mockRejectedValueOnce(Error('offline')).mockRejectedValueOnce(Error('offline')).mockResolvedValueOnce({source:'fixed',provider:'ollama'})
  await import('../orchestration/live')
  expect(actions).toEqual(['load','probe','save','test','save','save','save','check','save','patch','save'])
  expect(state).toMatchObject({next:5,tirionFailure:'offline',build:{provider:'ollama'}})
})
it('stops before probing when scout finds no suspicion',async()=>{
  const {actions,state}=setup(0)
  vi.mocked(askLLM).mockResolvedValue('{"found":false}')
  await import('../orchestration/live')
  expect(state).toMatchObject({next:5,stop:'No documented suspicion'})
  expect(actions).toEqual(['load','save'])
})
it('rejects invalid step indexes before invoking models',async()=>{
  setup(-1)
  await expect(import('../orchestration/live')).rejects.toThrow('Invalid checkpoint')
  expect(askLLM).not.toHaveBeenCalled()
})

it.each(['-c','../job','night/'+'a'.repeat(40)+'/0/'+'b'.repeat(24)+';whoami','--help',''])('blocks invalid keys before spawning %s',async bad=>{
  process.argv[2]=bad
  await expect(import('../orchestration/live')).rejects.toThrow('Invalid case identifier')
  expect(execFileSync).not.toHaveBeenCalled()
})
it('keeps model output and paths in stdin through all five stages',async()=>{
  const {actions,state}=setup(0)
  vi.mocked(askLLM)
    .mockResolvedValueOnce(JSON.stringify({found:true,suspectedBug:'wrong operator',reasoning:'subtracts',severity:'high'}))
    .mockResolvedValueOnce(JSON.stringify({testName:'test_add',input:'[2,3]',expectedBehavior:'5',predictedActualBehavior:'-1',assertion:'equals 5'}))
    .mockResolvedValueOnce(JSON.stringify({args:[2,3],expected:5}))
  vi.mocked(blue).mockResolvedValueOnce({source:'-c ; echo never',provider:'tirion-build'} as any)
  await import('../orchestration/live')
  expect(actions).toEqual(['load','save','reference','save','probe','save','test','save','check','save','patch','save'])
  expect(state.next).toBe(5)
  for(const [exe,args] of vi.mocked(execFileSync).mock.calls){
    expect(exe).toMatch(/\.venv\/bin\/python$/)
    expect(args).toEqual(['-m','backend.night','stage'])
  }
})
it('local mode never requests a hosted build',async()=>{
  setup(3)
  process.env={...process.env,PROOFSHIFT_LOCAL_ONLY:'1'}
  vi.mocked(blue).mockResolvedValue({source:'fixed',provider:'ollama'})
  await import('../orchestration/live')
  expect(blue).toHaveBeenCalledExactlyOnceWith(expect.anything(),false)
})
it.each(['matched','Unsupported positional example','Unconfirmed probe: error/collection'])('does not repair an unconfirmed probe %s',async verdict=>{
  const {state}=setup(2)
  const original=vi.mocked(execFileSync).getMockImplementation()!
  vi.mocked(execFileSync).mockImplementation(((exe:any,args:any,options:any)=>{
    if(JSON.parse(options.input).action==='probe') return verdict
    return original(exe,args,options)
  }) as any)
  await import('../orchestration/live')
  expect(state).toMatchObject({next:5,stop:verdict==='matched'?'No assertion mismatch':verdict})
  expect(blue).not.toHaveBeenCalled()
})
it('resumes the last allowed attempt without fallback or publication',async()=>{
  const {actions,state}=setup(3)
  Object.assign(state,{attempts:2,tirionFailure:'offline'})
  process.env={...process.env,PROOFSHIFT_REQUIRE_TIRION:'1'}
  vi.mocked(blue).mockRejectedValue(Error('offline'))
  await import('../orchestration/live')
  expect(blue).toHaveBeenCalledExactlyOnceWith(expect.anything(),true)
  expect(state).toMatchObject({attempts:3,next:5,stop:expect.stringContaining('budget exhausted')})
  expect(actions).not.toContain('patch')
})

it.each(['Tirion provider rate limited','Tirion provider authentication failed'])('parks immediately on %s',async reason=>{
  const {state,actions}=setup(3)
  vi.mocked(blue).mockRejectedValue(Error(reason))
  await import('../orchestration/live')
  expect(blue).toHaveBeenCalledOnce()
  expect(state).toMatchObject({next:5,attempts:1,stop:reason})
  expect(actions).not.toContain('patch')
})
