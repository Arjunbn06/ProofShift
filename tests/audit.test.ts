import {afterEach,expect,it,vi} from 'vitest'
import {execFileSync} from 'node:child_process'
import {askLLM} from '../integrations/ollama'
import {renameSync,existsSync,writeFileSync} from 'node:fs'
vi.mock('../integrations/ollama',()=>({askLLM:vi.fn()}))
vi.mock('node:child_process',()=>({execFileSync:vi.fn()}))
vi.mock('node:fs',async original=>({...await original<typeof import('node:fs')>(),
  existsSync:vi.fn(),mkdirSync:vi.fn(),renameSync:vi.fn(),writeFileSync:vi.fn(),appendFileSync:vi.fn()}))
afterEach(()=>{vi.resetModules();vi.resetAllMocks();vi.unstubAllEnvs()})
function setup(passed=3){
  const tasks=['first','second','third'].map(id=>({id,module:'runner',line:3}))
  vi.mocked(execFileSync).mockReturnValueOnce('revision').mockReturnValueOnce(JSON.stringify(tasks))
    .mockReturnValueOnce(JSON.stringify({status:'passed',passed,collected:3}))
    .mockReturnValueOnce(JSON.stringify({status:'passed',passed:3,collected:3}))
    .mockReturnValueOnce(JSON.stringify({status:'failed',kind:'assertion',failed:1,collected:3}))
}
it('skips durable checkpoints, reviews survivors and retains actual outcomes',async()=>{
  setup()
  vi.mocked(existsSync).mockReturnValueOnce(true)
  vi.mocked(askLLM).mockResolvedValue('Check boundary')
  await import('../orchestration/audit')
  expect(renameSync).toHaveBeenCalledTimes(2)
  expect(askLLM).toHaveBeenCalledOnce()
  expect(vi.mocked(writeFileSync).mock.calls.map(c=>JSON.parse(String(c[1])).outcome)).toEqual(['survived','detected'])
})
it('refuses a zero-test baseline',async()=>{
  setup(0)
  await expect(import('../orchestration/audit')).rejects.toThrow('Baseline failed')
  expect(renameSync).not.toHaveBeenCalled()
})

it('uses fixed executable paths and drops inherited command search paths and secrets', async () => {
  vi.stubEnv('PATH', '/tmp/untrusted')
  vi.stubEnv('PYTHONPATH', '/tmp/untrusted')
  vi.stubEnv('SONAR_TOKEN', 'test-secret')
  setup()
  vi.mocked(existsSync).mockReturnValueOnce(true)
  vi.mocked(askLLM).mockResolvedValue('Check boundary')
  await import('../orchestration/audit')
  const calls = vi.mocked(execFileSync).mock.calls
  expect(calls[0]?.[0]).toBe('/usr/bin/git')
  expect(calls[1]?.[0]).toMatch(/^\/.+\/\.venv\/bin\/python$/)
  for (const [, , options] of calls) {
    expect(options?.env?.PATH).toBe('/usr/bin:/bin')
    expect(options?.env).not.toHaveProperty('PYTHONPATH')
    expect(options?.env).not.toHaveProperty('SONAR_TOKEN')
  }
})
