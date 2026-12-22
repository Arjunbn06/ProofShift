import {it,vi,expect,afterEach} from 'vitest'
import {blue} from '../orchestration/blue'
import {run} from '../orchestration/sandbox'
vi.mock('../orchestration/blue',()=>({blue:vi.fn()}))
vi.mock('../orchestration/sandbox',async orig=>({...await orig<typeof import('../orchestration/sandbox')>(),run:vi.fn()}))
afterEach(()=>{vi.resetModules();vi.resetAllMocks();vi.restoreAllMocks();vi.unstubAllGlobals()})
it.each([true,false])('requires verified tool execution and Docker success %s',async success=>{
  vi.stubGlobal('process',{...process,exitCode:0})
  vi.spyOn(console,'error').mockImplementation(()=>{})
  vi.mocked(run).mockResolvedValueOnce({kind:'behavioral_failure',code:1,output:'failure'})
    .mockResolvedValueOnce({kind:'passed',code:0,output:'OK'})
  if(success) vi.mocked(blue).mockResolvedValue({provider:'tirion-build',source:'fixed'} as any)
  else vi.mocked(blue).mockRejectedValue(Error('Unverified Tirion build: steps=2 calls=1 successes=0 errors=0 denials=1'))
  await import('../orchestration/arithmetic-smoke')
  expect(process.exitCode).toBe(success?0:1)
  expect(run).toHaveBeenCalledTimes(success?2:1)
})
it('refuses to claim a repair when Sonar is unavailable',async()=>{
  vi.stubGlobal('process',{...process,argv:['node','smoke','--sonar'],exitCode:0})
  vi.mocked(run).mockResolvedValueOnce({kind:'behavioral_failure',code:1,output:'failure'})
    .mockResolvedValueOnce({kind:'passed',code:0,output:'OK'})
  vi.mocked(blue).mockResolvedValue({provider:'tirion-build',source:'fixed'} as any)
  vi.doMock('node:child_process',()=>({execFileSync:vi.fn(()=>JSON.stringify({verified:false}))}))
  try{
    await import('../orchestration/arithmetic-smoke')
    expect(process.exitCode).toBe(2)
  }finally{vi.doUnmock('node:child_process')}
})
