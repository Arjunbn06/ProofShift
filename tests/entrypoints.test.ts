import {it,expect,vi,afterEach,beforeEach} from 'vitest'
import {readFileSync} from 'node:fs'
import {pipeline} from '../orchestration/workflow'
vi.mock('../orchestration/workflow',()=>({pipeline:vi.fn()}))
beforeEach(()=>{
  vi.stubGlobal('process',{...process,argv:['node','entry'],exitCode:0})
  vi.spyOn(console,'log').mockImplementation(()=>{})
  vi.spyOn(console,'error').mockImplementation(()=>{})
})
afterEach(()=>{vi.unstubAllGlobals();vi.restoreAllMocks();vi.resetModules();vi.clearAllMocks()})
it.each([['other',''],['ollama','../arbitrary.json']])('rejects unsuitable mode/path %s',async(mode,file)=>{
  process.argv.push(mode,file)
  await expect(import('../orchestration/cli')).rejects.toThrow()
  expect(pipeline).not.toHaveBeenCalled()
})
it.each([true,false])('maps verification to exit status %s',async accepted=>{
  if(accepted) process.argv.push('tirion','orchestration/checkout.json')
  vi.mocked(pipeline).mockResolvedValue({verification:{accepted}} as any)
  await import('../orchestration/cli')
  expect(process.exitCode).toBe(accepted?0:1)
})
it('distinguishes an execution error from rejection',async()=>{
  vi.mocked(pipeline).mockRejectedValue(Error('offline'))
  await import('../orchestration/cli')
  expect(process.exitCode).toBe(2)
})
it.each(['0','NaN','86401'])('rejects invalid duration %s',async duration=>{
  process.argv.push(duration)
  await expect(import('../orchestration/endurance')).rejects.toThrow('Invalid duration')
})
it('records a real bounded property batch and matching counters',async()=>{
  process.argv.push('0.1')
  await import('../orchestration/endurance')
  const dir=vi.mocked(console.log).mock.calls[0]![0]
  const summary=JSON.parse(readFileSync(dir+'/morning.json','utf8'))
  const events=readFileSync(dir+'/events.jsonl','utf8').trim().split('\n').map(line=>JSON.parse(line))
  expect(summary.status).toBe('finished')
  expect(summary.checks).toBeGreaterThanOrEqual(60000)
  expect(summary.checks).toBe(summary.batches*60000)
  expect(events.at(-1).event).toBe('finished')
  expect(events[1].accepted).toBe(30000)
},15000)
