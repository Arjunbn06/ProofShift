import {createEventWorkflow, workflowEvent} from '@future-agi/omega-core'
import {resolve} from 'node:path'
import {execFileSync} from 'node:child_process'
import {scout} from '../agents/scout'
import {redTeam} from '../agents/red-team'
import {askLLM} from '../integrations/ollama'
import {blue} from './blue'
import type {BugTask} from '../contracts/types'

type Progress={next:number,task?:BugTask,example?:unknown,stop?:string,tirionFailure?:string,build?:Awaited<ReturnType<typeof blue>>}
const key=process.argv[2] ?? ''
const python=(action:string,input:unknown=null)=>execFileSync(resolve('.venv/bin/python'),
  ['-m','backend.night',action,key],{
    input:JSON.stringify(input),encoding:'utf8',timeout:150000,
    env:{...process.env,PATH:'/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin'}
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
    s.example=JSON.parse(await askLLM('Return only JSON for one case {"args":[1,2],"expected":3}. Predict the required return value solely from the docstring. No code.',JSON.stringify({contract:job.requirements,plan})))
  },
  async()=>{
    if(python('probe',s.example)!=='confirmed') s.stop='No assertion mismatch'
  },
  async()=>{
    const input={source:original,requirements:job.requirements,
      test:JSON.parse(python('test'))}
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
