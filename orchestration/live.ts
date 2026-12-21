import {createEventWorkflow, workflowEvent} from '@future-agi/omega-core'
import {readFileSync,writeFileSync,renameSync,existsSync} from 'node:fs'
import {join} from 'node:path'
import {execFileSync} from 'node:child_process'
import {scout} from '../agents/scout'
import {redTeam} from '../agents/red-team'
import {askLLM} from '../integrations/ollama'
import {blue} from './blue'
import type {BugTask} from '../contracts/types'

const dir=process.argv[2]!
const path=join(dir,'progress.json')
const job=JSON.parse(readFileSync(join(dir,'job.json'),'utf8'))
type Progress={next:number,task?:BugTask,example?:unknown,stop?:string,tirionFailure?:string,build?:Awaited<ReturnType<typeof blue>>}
const s:Progress=existsSync(path)?JSON.parse(readFileSync(path,'utf8')):{next:0}
const python=(action:string,input:unknown)=>execFileSync('.venv/bin/python',
  ['-m','backend.night',action,dir],{input:JSON.stringify(input),encoding:'utf8',timeout:150000}).trim()
const steps=[
  async()=>{
    const task=await scout(job.file,job.requirements)
    if(task) s.task=task
    else s.stop='No documented suspicion'
  },
  async()=>{
    const plan=await redTeam(s.task!,job.requirements)
    s.example=JSON.parse(await askLLM('Return only JSON for one case {"args":[1,2],"expected":3}. Predict the required return value solely from the docstring. No code.',JSON.stringify({contract:job.requirements,plan})))
  },
  async()=>{
    if(python('probe',s.example)!=='confirmed') s.stop='No assertion mismatch'
  },
  async()=>{
    const input={source:readFileSync(job.file,'utf8'),requirements:job.requirements,
      test:readFileSync(join(dir,'test_reproducer.py'), 'utf8')}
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
  writeFileSync(path+'.tmp',JSON.stringify(s),{flush:true})
  renameSync(path+'.tmp',path)
  return events[s.next]!.with()
}))
if(s.next<steps.length) await flow.run(events[s.next]!.with(),{until:events.at(-1)!})
