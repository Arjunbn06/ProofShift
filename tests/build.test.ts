import {it,vi,expect,afterEach} from 'vitest'
import {mkdtemp,readFile,writeFile,rm,symlink} from 'node:fs/promises'
import {join} from 'node:path'
import {tmpdir} from 'node:os'
import {blue} from '../orchestration/blue'
import {runTirion} from '../integrations/tirion'

const fake=vi.hoisted(()=>({mode:'ok',path:''}))
vi.mock('node:child_process',async original=>{
  const cp=await original<typeof import('node:child_process')>()
  return {...cp,execFile:(file:string,args:string[],opts:any,callback:any)=>{
    if(file!=='tirion') return cp.execFile(file,args,opts,(err,stdout,stderr)=>callback(err,{stdout,stderr}))
    fake.path=opts.cwd
    const write=async()=>{
      expect(args).toContain('fail-on-ask')
      expect(opts.env.TIRION_BUILD_BASE_MODEL).toBe('openrouter/free')
      if(fake.mode==='fail') throw Object.assign(Error('private'),{code:9,stderr:'private'})
      const path=join(opts.cwd,'candidate.py')
      if(fake.mode==='link') await symlink('original.py',path)
      else await writeFile(path,fake.mode==='empty'?'':fake.mode==='same'?'old':'new')
      return {stdout:JSON.stringify({exit_code:0,outcome:{status:'completed'},session_id:'session',
        model_steps:2,tools:{calls:1,successes:1,errors:0,denials:0}})}
    }
    write().then(r=>callback(null,r),err=>callback(err))
  }}
})
afterEach(()=>{fake.mode='ok'})
it('isolates the build in a disposable Git worktree and checks provenance',async()=>{
  const result=await blue({source:'old'},true)
  expect(result).toMatchObject({source:'new',session:'session',provider:'tirion-build'})
  await expect(readFile(join(fake.path,'original.py'))).rejects.toThrow()
})
it.each(['link','empty','same','fail'])('rejects unsafe or unsuccessful builds: %s',async mode=>{
  fake.mode=mode
  await expect(blue({source:'old'},true)).rejects.toThrow(/Invalid build output|Unchanged build|Tirion process failed \(9\)$/)
})
it('refuses a preexisting candidate',async()=>{
  const dir=await mkdtemp(join(tmpdir(),'proofshift-test-'))
  try{
    await writeFile(join(dir,'candidate.py'),'old')
    await expect(runTirion('test',dir)).rejects.toThrow('Output already exists')
  }finally{await rm(dir,{recursive:true,force:true})}
})
