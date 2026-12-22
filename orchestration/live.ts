import {createEventWorkflow, workflowEvent} from '@future-agi/omega-core'
import {fileURLToPath} from 'node:url'
import {execFileSync} from 'node:child_process'
import {scout} from '../agents/scout'
import {redTeam} from '../agents/red-team'
import {askLLM} from '../integrations/ollama'
import {cleanJSON} from '../contracts/json-clean'
import {blue} from './blue'
import type {BugTask} from '../contracts/types'

type Progress={next:number,attempts?:number,feedback?:string,task?:BugTask,example?:unknown,stop?:string,tirionFailure?:string,build?:Awaited<ReturnType<typeof blue>>}
const key=process.argv[2] ?? ''
if(!/^night\/(?:[a-f0-9]{40}|[a-f0-9]{64})\/-?[0-9]+\/[a-f0-9]{24}$/.test(key))
  throw Error('Invalid case identifier')
const executable=fileURLToPath(new URL('../.venv/bin/python',import.meta.url))
const python=(action:'load'|'save'|'probe'|'test'|'patch'|'check'|'reference',data:unknown=null)=>
  execFileSync(executable,['-m','backend.night','stage'],{
    input:JSON.stringify({action,key,data}),encoding:'utf8',timeout:150000,
    env:{PATH:'/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin',
      HOME:process.env.HOME, RUNS_DIR:process.env.RUNS_DIR, DOCKER_HOST:process.env.DOCKER_HOST,
      DOCKER_IMAGE:process.env.DOCKER_IMAGE}
  }).trim()
const {job, original, state}=JSON.parse(python('load'))
const s:Progress=state
if(!Number.isSafeInteger(s.attempts??0)||(s.attempts??0)<0||(s.attempts??0)>3) throw Error('Invalid checkpoint')
if(!Number.isInteger(s.next) || s.next<0 || s.next>5) throw Error('Invalid checkpoint')
const steps=[
  async()=>{
    const task=await scout(job.file,job.requirements,askLLM,original)
    if(task) s.task=task
    else s.stop='No documented suspicion'
  },
  async()=>{
    const plan=await redTeam(s.task!,job.requirements,original)
    let correction=''
    if(job.module==='pricing.calculator' && job.fn==='calculate_line_total'){
      // Exercise both a nonzero discount and a nonzero tax in the same case.
      const values=[10+Number.parseInt(key.slice(-4),16)%990,1+Number.parseInt(key.slice(-6,-4),16)%9,15,0.08]
      const reference=JSON.parse(python('reference',values))
      if(reference){s.example=reference;return}
    }
    for(let attempt=0;attempt<3;attempt++){
      const raw=await askLLM('Return only JSON with args (array of positional values) and expected (exact return value of the declared type). No wrapper around expected. Derive from the contract. Use {"unsupported":true} if indeterminate. '+correction,JSON.stringify({contract:job.requirements,plan}))
      try{
        const example=JSON.parse(cleanJSON(raw))
        if(example?.unsupported===true) break
        if(!Array.isArray(example?.args) || example.args.length>32) throw Error()
        const reference=JSON.parse(python('reference',example.args))
        if(reference){s.example=reference;return}
        if(!Object.hasOwn(example,'expected') || example.expected?.unsupported===true ||
           Object.keys(example).length!==2 || JSON.stringify(example).length>4096) throw Error()
        s.example=example
        return
      }catch{
        correction='Previous example was malformed. Supply exactly args and expected.'
      }
    }
    s.stop='No deterministic example'
  },
  async()=>{
    const verdict=python('probe',s.example)
    if(verdict==='matched') s.stop='No assertion mismatch'
    else if(verdict!=='confirmed') s.stop=verdict
  },
  async()=>{
    const test=JSON.parse(python('test'))
    while((s.attempts ?? 0)<3){
      s.attempts=(s.attempts ?? 0)+1
      s.next=3
      python('save',s)
      const input={source:original,requirements:job.requirements,test,feedback:s.feedback}
      try{
        const local=process.env.PROOFSHIFT_LOCAL_ONLY==='1'
        const fallback=s.attempts===3 && !!s.tirionFailure && process.env.PROOFSHIFT_REQUIRE_TIRION!=='1'
        s.build=await blue(input,!local && !fallback)
      }catch(error){
        s.tirionFailure=error instanceof Error?error.message:'Tirion failed'
        if(s.tirionFailure==='Tirion provider rate limited'||s.tirionFailure==='Tirion provider authentication failed'){
          s.stop=s.tirionFailure
          return
        }
        s.feedback='Previous build failed. Use only write_file with then_run set to JSON null.'
        continue
      }
      const verdict=python('check',s.build.source)
      if(verdict==='passed') return
      s.feedback=verdict
      delete s.build
    }
    s.stop='Repair budget exhausted: '+(s.feedback ?? 'interrupted')
  },
  async()=>{python('patch',s.build?.source)}

]
const flow=createEventWorkflow({name:'ProofShiftLocal'})
const events=['Scout','RedTeam','DockerEvidence','Tirion','Patch','Done'].map(name=>workflowEvent({name}))
steps.forEach((step,i)=>flow.handle([events[i]!],async()=>{
  console.log(JSON.stringify({
    timestamp: new Date().toISOString(),
    case: key,
    stage: i,
    event: 'stage_started'
  }))
  const started = Date.now()
  try {
    await step()
  } catch (error) {
    console.log(JSON.stringify({
      timestamp: new Date().toISOString(),
      case: key,
      stage: i,
      event: 'stage_failed',
      elapsed_ms: Date.now() - started
    }))
    throw error
  }
  s.next=s.stop?steps.length:i+1
  python('save',s)
  console.log(JSON.stringify({
    timestamp: new Date().toISOString(),
    case: key,
    stage: i,
    event: 'checkpoint_saved',
    next: s.next,
    elapsed_ms: Date.now() - started
  }))
  return events[s.next]!.with()
}))
if(s.next<steps.length) await flow.run(events[s.next]!.with(),{until:events.at(-1)!})
