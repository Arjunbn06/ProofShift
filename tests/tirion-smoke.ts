import {blue} from '../orchestration/blue'
import assert from 'node:assert/strict'

async function smoke(){
  const result=await blue({source:'def add(a, b):\n    return a - b\n',
    requirements:'Replace subtraction with addition. Return a + b.'},true)
  assert.match(result.source,/return\s+a\s*\+\s*b/)
  console.log(JSON.stringify(result))
}
smoke().catch(e=>{console.error(e.message);process.exitCode=1})
