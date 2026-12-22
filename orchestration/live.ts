import {createEventWorkflow, workflowEvent} from '@future-agi/omega-core'
import {fileURLToPath} from 'node:url'
import {execFileSync} from 'node:child_process'
import {scout} from '../agents/scout'
import {redTeam} from '../agents/red-team'
import {askLLM} from '../integrations/ollama'
import {blue} from './blue'
import type {BugTask} from '../contracts/types'

type Progress={next:number,task?:BugTask,example?:unknown,stop?:string,tirionFailure?:string,build?:Awaited<ReturnType<typeof blue>>}
const key=process.argv[2] ?? ''
if(!/^night\/(?:[a-f0-9]{40}|[a-f0-9]{64})\/-?[0-9]+\/[a-f0-9]{24}$/.test(key))
  throw Error('Invalid case identifier')
const executable=fileURLToPath(new URL('../.venv/bin/python',import.meta.url))
const python=(action:'load'|'save'|'probe'|'test'|'patch',data:unknown=null)=>
  execFileSync(executable,['-m','backend.night','stage'],{
    input:JSON.stringify({action,key,data}),encoding:'utf8',timeout:150000,
    env:{PATH:'/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin',
      HOME:process.env.HOME, RUNS_DIR:process.env.RUNS_DIR, DOCKER_HOST:process.env.DOCKER_HOST,
      DOCKER_IMAGE:process.env.DOCKER_IMAGE}
  }).trim()
const {job, original, state}=JSON.parse(python('load'))
const s:Progress=state
if(!Number.isInteger(s.next) || s.next<0 || s.next>5) throw Error('Invalid checkpoint')
const steps=[
  async()=>{
    const task=await scout(job.file,job.requirements,askLLM,original)
    if(task) s.task=task
    else s.stop='No documented suspicion'
  },
  async()=>{
    const plan=await redTeam(s.task!,job.requirements,original)
    s.example=JSON.parse(await askLLM('Return only JSON with args (an array of positional arguments) and expected (the exact JSON return value). Match the signature, argument types and arity. Use no arguments for zero-argument functions. If a deterministic return value cannot be inferred from the contract, return {"unsupported":true}. No code.',JSON.stringify({contract:job.requirements,plan})))
    if((s.example as {unsupported?:boolean})?.unsupported===true) s.stop='No deterministic example'
  },
  async()=>{
    const verdict=python('probe',s.example)
    if(verdict==='matched') s.stop='No assertion mismatch'
    else if(verdict!=='confirmed') s.stop=verdict
  },
  async()=>{
    const input={source:original,requirements:job.requirements,
      test:JSON.parse(python('test'))}
    if(process.env.PROOFSHIFT_LOCAL_ONLY==='1'){
      s.build=await blue(input,false)
      return
    }
    try{
      s.build=await blue(input,true)
    }catch(error){
      s.tirionFailure=error instanceof Error?error.message:'Tirion failed'
      s.build=await blue(input,false)
    }
  },
  async()=>{python('patch',s.build?.source)}
]
const flow=createEventWorkflow({name:'ProofShiftLocal'})
const events=['Scout','RedTeam','DockerEvidence','Tirion','Patch','Done'].map(name=>workflowEvent({name}))
steps.forEach((step,i)=>flow.handle([events[i]!],async()=>{
  await step()
  s.next=s.stop?steps.length:i+1
  python('save',s)
  return events[s.next]!.with()
}))
if(s.next<steps.length) await flow.run(events[s.next]!.with(),{until:events.at(-1)!})
