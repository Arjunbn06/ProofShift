import {execFile} from 'node:child_process'
import {promisify} from 'node:util'
import {lstat, readFile, mkdir, writeFile} from 'node:fs/promises'
import {join} from 'node:path'

export interface TirionResult {
  session_id:string
  outcome:{status:string}
  exit_code:number
  model_steps:number
  tools:{calls:number; successes:number; errors:number; denials:number}
}

export function verifyBuild(r:TirionResult){
  if(r.exit_code!==0 || r.outcome?.status!=='completed' || !r.session_id ||
     !(r.model_steps>0 && r.tools?.calls>0 && r.tools.successes>0) ||
     r.tools.errors!==0 || r.tools.denials!==0) {
    const count=(value:unknown)=>Number.isSafeInteger(value)?value:'unknown'
    throw Error('Unverified Tirion build: steps='+count(r.model_steps)+
      ' calls='+count(r.tools?.calls)+' successes='+count(r.tools?.successes)+
      ' errors='+count(r.tools?.errors)+' denials='+count(r.tools?.denials))
  }
}

export async function runTirion(prompt:string, cwd:string){
  const provider=process.env.PROOFSHIFT_PROVIDER ?? 'openrouter'
  if(provider!=='groq' && provider!=='openrouter') {
    throw Error('Unsupported repair provider')
  }
  const model=provider==='groq'?'openai/gpt-oss-120b':'openrouter/free'
  const path=join(cwd,'candidate.py')
  if(await lstat(path).catch(()=>null)) throw Error('Output already exists')
  const privateTmp=join(cwd,'.tirion-tmp')
  await mkdir(privateTmp,{mode:0o700})
  const env={
    HOME:process.env.HOME, PATH:process.env.PATH, TMPDIR:privateTmp,
    GROQ_API_KEY:provider==='groq'?process.env.GROQ_API_KEY:undefined,
    OPENROUTER_API_KEY:provider==='openrouter'?process.env.OPENROUTER_API_KEY:undefined,
    TIRION_BUILD_PROVIDER_PROFILE:provider,
    TIRION_BUILD_BASE_MODEL:model
  }
  const {stdout}=await promisify(execFile)('tirion',[
    '--mode','build',
    '--access','workspace','--allow-tool','*write_file*','--shell-sandbox','required',
    '--prompt-permission-mode','fail-on-ask','--timeout','180','--max-model-requests','6',
    '--format','result-json','--prompt',prompt
  ],{cwd,env,timeout:205000,maxBuffer:1048576}).catch(e=>{
    const detail=String(e.stderr ?? '')+' '+String(e.stdout ?? '')
    if(/tool call validation failed|did not match schema/i.test(detail)) throw Error('Tirion write_file schema rejected')
    if(/rate.limit|too many requests/i.test(detail)) throw Error('Tirion provider rate limited')
    if(/unauthorized|invalid.api.key/i.test(detail)) throw Error('Tirion provider authentication failed')
    throw Error('Tirion process failed ('+e.code+')')
  })
  const r:TirionResult=JSON.parse(stdout)
  verifyBuild(r)
  const file=await lstat(path)
  if(!file.isFile() || file.nlink!==1 || !file.size || file.size>16000) throw Error('Invalid build output')
  return {source:await readFile(path,'utf8'),provider:'tirion-build',model,session:r.session_id,tools:r.tools}
}
