import {createEventWorkflow,workflowEvent} from '@future-agi/omega-core'
import {readFileSync,writeFileSync,appendFileSync,renameSync,mkdirSync,existsSync} from 'node:fs'
import {join} from 'node:path'
import {createHash} from 'node:crypto'
import {scout} from '../agents/scout'
import {redTeam,type TestPlan} from '../agents/red-team'
import {askLLM} from '../integrations/ollama'
import type {BugTask,Evidence,Repair,Verification} from '../contracts/types'
import {generate,run,type Case,image} from './sandbox'
import {blue} from './blue'

export interface Job {
  file:string; fn:string; requirements:string; reference:string
  regression:Case[]; hidden:Case[]
}
type State={
  next:number; task?:BugTask; plan?:TestPlan; suite?:string; evidence?:Evidence
  candidate?:string; repair?:Repair; verification?:Verification
  reason?:string; build?:object; checks:Record<string,Awaited<ReturnType<typeof run>>>
}
export async function pipeline(job:Job,mode:'ollama'|'tirion'|'fixture',root:string,
  fixture?:{test:Case,source:string},pauseAfter=''){
  if ((mode==="fixture")!==Boolean(fixture)) throw Error("Fixture mode mismatch")
  const {file,fn,requirements,reference}=job
  const source=readFileSync(file,'utf8')
  const regression=generate(fn,job.regression),hidden=generate(fn,job.hidden)
  const key=createHash('sha256').update(JSON.stringify([job,source,mode,fixture,image,1])).digest('hex')
  const dir=join(root,key)
  mkdirSync(dir,{recursive:true,mode:0o700})
  const path=join(dir,'state.json')
  const save=(name:string,data:string)=>{
    const dest=join(dir,name),tmp=dest+'.'+process.pid+'.tmp'
    writeFileSync(tmp,data,{flush:true})
    renameSync(tmp,dest)
    return dest
  }
  const log=(event:string,details:object={})=>appendFileSync(join(dir,'events.jsonl'),
    JSON.stringify({at:new Date().toISOString(),mode,event,...details})+'\n')
  const s:State=existsSync(path)?JSON.parse(readFileSync(path,'utf8')):{next:0,checks:{}}
  const reject=(reason:string)=>{
    s.reason=reason
    if(s.task) s.task.status='rejected'
  }
  async function check(name:string,code:string,test:string,policy=''){
    const result=await run(code,test,policy)
    s.checks[name]=result
    log(name,{kind:result.kind,code:result.code})
    if(['execution_error','timeout'].includes(result.kind)) throw Error(name+' '+result.kind+' '+result.output.slice(0,300))
    return result.kind==='passed'
  }
  const stages={
    async scout(){
      const task=fixture?{taskId:'fixture-'+key.slice(0,12),filePath:file,suspectedBug:requirements,
        reasoning:'Controlled benchmark',severity:'medium' as const,status:'pending' as const}:await scout(file,requirements)
      if(!task) return reject('No suspicion')
      s.task=task
    },
    async red(){
      let assertion=fixture?.test
      if(!fixture){
        s.plan=await redTeam(s.task!,requirements,source)
        const raw=await askLLM('Return only JSON. Encode one failing case from the plan. Use positional arguments. For an exception use {"args":[1,-1],"raises":"ValueError"}. Otherwise use {"args":[1,2],"expected":2}. Use the required behavior.',JSON.stringify({fn,requirements,plan:s.plan}))
        assertion=JSON.parse(raw)
      }
      s.suite=generate(fn,[assertion!])
      save('test_evidence.py',s.suite)
      s.task!.status='test_generated'
    },
    async evidence(){
      await check('original',source,s.suite!)
      const confirmed=s.checks.original!.kind==='behavioral_failure' &&
        await check('reference',reference,s.suite!)
      s.evidence={taskId:s.task!.taskId,testPath:join(dir,'test_evidence.py'),
        failureReproduced:confirmed,output:s.checks.original!.output}
      if(!confirmed) return reject('Unconfirmed evidence')
      if(!await check('baseline',source,regression)||!await check('referenceRegression',reference,regression)||
         !await check('referenceHidden',reference,hidden)) return reject('Invalid baseline or oracle')
      s.task!.status='evidence_confirmed'
    },
    async repair(){
      const result=fixture?{source:fixture.source,provider:'fixture'}:await blue({
        source,requirements,test:s.suite,failure:s.evidence!.output},mode==='tirion')
      const {source:candidate,...metadata}=result
      s.build=metadata
      if(typeof candidate!=='string'||!candidate.trim()||candidate.length>16000) throw Error('Invalid repair response')
      if(candidate.trim()===source.trim()) return reject('Unchanged candidate')
      s.candidate=candidate
      s.repair={taskId:s.task!.taskId,patchPath:save('candidate.py',candidate),changedFiles:[file]}
      s.task!.status='repair_generated'
    },
    async judge(){
      const c=s.candidate!
      const evidenceTestPassed=await check('candidateEvidence',c,s.suite!)
      const regressionPassed=await check('candidateRegression',c,regression)
      const hiddenTestsPassed=await check('candidateHidden',c,hidden)
      const localPolicyPassed=await check('localPolicy',c,s.suite!,fn)
      const accepted=evidenceTestPassed&&regressionPassed&&hiddenTestsPassed&&localPolicyPassed
      s.verification={taskId:s.task!.taskId,evidenceTestPassed,regressionPassed,hiddenTestsPassed,localPolicyPassed,accepted}
      s.task!.status=accepted?'accepted':'rejected'
      if(!accepted) reject('Judge rejected candidate')
    }
  }
  const steps=Object.entries(stages)
  const flow=createEventWorkflow({name:'ProofShift'})
  const events=[...Object.keys(stages),'done'].map(name=>workflowEvent({name}))
  const done=events.at(-1)!
  steps.forEach(([name,step],i)=>flow.handle([events[i]!],async()=>{
    log('start',{name})
    try{
      if(readFileSync(file,'utf8')!==source) throw Error('Input changed')
      await step()
      s.next=s.reason?steps.length:i+1
      save('state.json',JSON.stringify(s,null,2))
      log('checkpoint',{name,status:s.task?.status,reason:s.reason})
      if(pauseAfter===name) throw Error('Simulated interruption')
      return events[s.next]!.with()
    }catch(error){log('error',{name,error:String(error)});throw error}
  }))
  console.log(dir)
  if(s.next<steps.length) await flow.run(events[s.next]!.with(),{until:done})
  return s
}
