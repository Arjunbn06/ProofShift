import {it,expect,vi,afterEach} from 'vitest'
import {execFileSync} from 'node:child_process'
import {askLLM} from '../integrations/ollama'
import {blue} from '../orchestration/blue'
vi.mock('node:child_process',async original=>({...await original<typeof import('node:child_process')>(),execFileSync:vi.fn()}))
vi.mock('../integrations/ollama',()=>({askLLM:vi.fn()}))
vi.mock('../orchestration/blue',()=>({blue:vi.fn()}))
afterEach(()=>{vi.resetModules();vi.resetAllMocks()})

function setup(next:number){
  const actions:string[]=[]
  const state={next,task:{filePath:'/forged',taskId:'case'},example:{args:[2,3],expected:5}}
  vi.mocked(execFileSync).mockImplementation((_,args:any,opts:any)=>{
    const action=args[2]
    actions.push(action)
    if(action==='load') return JSON.stringify({job:{file:'sample.py',requirements:'add'},original:'def add(a,b): return a-b',state})
    if(action==='test') return JSON.stringify('assert add(2,3)==5')
    if(action==='save') Object.assign(state,JSON.parse(opts.input))
    return action==='probe'?'confirmed':'ready'
  })
  return {actions,state}
}
it('resumes from probe, records provider failure and checkpoints the patch',async()=>{
  const {actions,state}=setup(2)
  vi.mocked(blue).mockRejectedValueOnce(Error('offline')).mockResolvedValueOnce({source:'fixed',provider:'ollama'})
  await import('../orchestration/live')
  expect(actions).toEqual(['load','probe','save','test','save','patch','save'])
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
