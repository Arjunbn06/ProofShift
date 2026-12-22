import {expect,it,vi,afterEach} from 'vitest'
import {api} from '../dashboard/src/api.js'
import {redTeam} from '../agents/red-team'
import {generate} from '../orchestration/sandbox'

afterEach(()=>vi.unstubAllGlobals())
it('uses supplied source even when a checkpoint names a different file', async()=>{
  const llm=vi.fn(async()=>JSON.stringify({testName:'test_x',input:'x',expectedBehavior:'x',predictedActualBehavior:'y',assertion:'x'}))
  await redTeam({filePath:'/does/not/exist',taskId:'case'} as any,'contract','trusted source',llm)
  expect(llm).toHaveBeenCalledWith(expect.any(String),expect.stringContaining('trusted source'))
})
it('rejects forged routes before fetch', async()=>{
  const fetch=vi.fn(async()=>({ok:true,json:()=>[]}))
  vi.stubGlobal('fetch',fetch)
  for(const id of ['..','R01/../health','//evil','R01?x','%2e%2e','R01#logs'])
    expect(()=>api.getRun(id)).toThrow()
  expect(()=>api.resourceSamples('1&x=2')).toThrow()
  expect(fetch).not.toHaveBeenCalled()
  await api.getRunResults('R100')
  expect(fetch).toHaveBeenCalledWith('/api/runs/R100/results',expect.anything())
})
it('generates literal assertions and rejects executable names',()=>{
  expect(generate('foo',[{args:[1],expected:2},{args:[],raises:'ValueError'}])).toContain('assertRaises(ValueError)')
  expect(()=>generate('x()', [{args:[],expected:1}])).toThrow()
  expect(()=>generate('foo',[{args:[],raises:'Exception()'}])).toThrow()
  expect(()=>generate('foo',[{args:[]}])).toThrow()
})
