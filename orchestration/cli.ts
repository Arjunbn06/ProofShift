import {readFileSync} from 'node:fs'
import {pipeline} from './workflow'
const mode=process.argv[2]??'ollama'
if(mode!=='ollama'&&mode!=='tirion') throw Error('Use ollama or tirion')
pipeline(JSON.parse(readFileSync(process.argv[3]??'orchestration/checkout.json','utf8')),mode,'logs/proofshift')
.then(s=>{
  console.log(JSON.stringify({task:s.task,build:s.build,verification:s.verification,reason:s.reason},null,2))
  if(!s.verification?.accepted) process.exitCode=1
}).catch(e=>{console.error(e);process.exitCode=2})
