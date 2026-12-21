import { readFileSync } from 'node:fs'
import { pipeline } from './workflow'

const mode = process.argv[2] ?? 'ollama'

if (mode !== 'ollama' && mode !== 'tirion') {
  throw Error('Use ollama or tirion')
}

const requested = process.argv[3]

if (requested && requested !== 'orchestration/checkout.json') {
  throw Error('Unsupported benchmark fixture')
}

const job = JSON.parse(
  readFileSync('orchestration/checkout.json', 'utf8')
)

pipeline(job, mode, 'logs/proofshift')
  .then(s => {
    console.log(JSON.stringify({
      task: s.task,
      build: s.build,
      verification: s.verification,
      reason: s.reason
    }, null, 2))

    if (!s.verification?.accepted) {
      process.exitCode = 1
    }
  })
  .catch(e => {
    console.error(JSON.stringify(String(e)))
    process.exitCode = 2
  })
