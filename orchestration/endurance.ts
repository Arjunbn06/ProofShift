import {createEventWorkflow, workflowEvent} from '@future-agi/omega-core'
import {execFileSync} from 'node:child_process'
import {mkdirSync,writeFileSync,appendFileSync,renameSync,mkdtempSync} from 'node:fs'
import {randomInt} from 'node:crypto'
import {performance} from 'node:perf_hooks'

const seconds=Number(process.argv[2] ?? 21600)
if(!Number.isFinite(seconds)||seconds<=0||seconds>86400) throw Error('Invalid duration')
const revision=execFileSync('/usr/bin/git',['rev-parse','HEAD'],{encoding:'utf8'}).trim()
mkdirSync('logs',{recursive:true})
const dir=mkdtempSync('logs/endurance-')
console.log(dir)
const started=new Date().toISOString()
const start=performance.now()
const elapsed=()=>Math.round(performance.now()-start)/1000
const summary={revision,started,requestedSeconds:seconds,batches:0,checks:0,mismatches:0,elapsedSeconds:0,maxGapSeconds:0}
const log=(event:object)=>appendFileSync(dir+'/events.jsonl',JSON.stringify({at:new Date().toISOString(),elapsed:elapsed(),...event})+'\n',{flush:true})
const save=(status:string)=>{
  summary.elapsedSeconds=elapsed()
  writeFileSync(dir+'/summary.tmp',JSON.stringify({...summary,status},null,2),{flush:true})
  renameSync(dir+'/summary.tmp',dir+'/morning.json')
}
log({event:'start',revision,seconds})
save('running')
async function batch(){
  const flow=createEventWorkflow({name:'ProofShiftPathAudit'})
  const scout=workflowEvent({name:'GenerateCases'})
  const judge=workflowEvent({name:'CheckBoundaries'})
  const done=workflowEvent({name:'Done'})
  let seed=0
  flow.handle([scout],async()=>{
    seed=randomInt(2**46)
    return judge.with()
  })
  flow.handle([judge],async()=>{
    const output=execFileSync('.venv/bin/python',['-m','scripts.properties',String(seed)],{
      encoding:'utf8',timeout:90000,env:{PATH:'/usr/bin:/bin',PYTHONDONTWRITEBYTECODE:'1'}
    })
    const result=JSON.parse(output)
    if(result.accepted+result.rejected!==60000) throw Error('Incomplete batch')
    summary.batches++
    summary.checks+=result.accepted+result.rejected
    summary.mismatches+=result.mismatches
    summary.maxGapSeconds=Math.max(summary.maxGapSeconds,elapsed()-summary.elapsedSeconds)
    log({event:'checked',seed,...result})
    save('running')
    return done.with()
  })
  await flow.run(scout.with(),{until:done})
}
try{
  while(elapsed()<seconds) await batch()
  log({event:'finished'})
  save(summary.mismatches?'findings':'finished')
  console.log(summary)
  if(summary.mismatches) process.exitCode=1
}catch(error){
  log({event:'interrupted'})
  save('interrupted')
  throw error
}
