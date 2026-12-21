import {execFile, spawnSync} from 'node:child_process'
import {randomUUID} from 'node:crypto'
import {classifyEvidence} from '../verification/evidence-gate'

export type Case = {args:unknown[], expected?:unknown, raises?:string}
export function generate(fn:string, cases:Case[]){
  if(!/^[A-Za-z][A-Za-z0-9_]*$/.test(fn)||!cases.length) throw Error('Invalid function or empty suite')
  const methods=cases.map((c,i)=>{
    if(!Array.isArray(c.args)||('expected' in c)===('raises' in c)) throw Error('Invalid assertion')
    const literal=(x:unknown)=>'json.loads('+JSON.stringify(JSON.stringify(x))+')'
    const call='target(*'+literal(c.args)+')'
    let assertion='self.assertEqual('+call+', '+literal(c.expected)+')'
    if('raises' in c){
      if(!/^(ValueError|TypeError|IndexError|KeyError|ZeroDivisionError|OverflowError)$/.test(String(c.raises))) throw Error('Unsupported exception')
      assertion='with self.assertRaises('+c.raises+'):\n            '+call
    }
    return '    def test_case_'+i+'(self):\n        '+assertion
  })
  return 'import unittest, json\nfrom subject import '+fn+' as target\nclass Behavior(unittest.TestCase):\n'+methods.join('\n')+'\n'
}

const bootstrap=String.raw`
import ast,json,sys,pathlib,unittest
source,suite,fn=json.load(sys.stdin)
tree=ast.parse(source)
if fn:
    funcs=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==fn]
    if len(funcs)!=1 or any(isinstance(n,(ast.Import,ast.ImportFrom,ast.Global,ast.Nonlocal)) or
        isinstance(n,ast.Attribute) and n.attr.startswith('_') or
        isinstance(n,ast.Name) and (n.id.startswith('__') or n.id in ('open','eval','exec','compile','globals','locals','getattr','setattr','exit','quit','breakpoint'))
        for n in ast.walk(tree)):
        sys.exit('Local candidate policy failed')
pathlib.Path('subject.py').write_text(source)
sys.path.insert(0,'/job')
import types
m=types.ModuleType('checks')
exec(compile(suite,'checks.py','exec'),m.__dict__)
r=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromModule(m))
sys.exit(0 if r.wasSuccessful() and not r.skipped else 1)
`
export const image='python@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc'
export function run(source:string,suite:string,policy='',timeout=12000){
  const name='proofshift-'+randomUUID()
  return new Promise<{kind:string,code:number,output:string}>(resolve=>{
    const child=execFile('/Applications/Docker.app/Contents/Resources/bin/docker',['run','--init','--rm','--pull=never','--name',name,'-i','--network=none','--read-only','--cap-drop=ALL','--security-opt=no-new-privileges','--memory=96m','--cpus=0.5','--pids-limit=16','--user=65534:65534','--tmpfs=/job:rw,noexec,nosuid,size=4m,mode=1777','-w','/job',image,'timeout','-s','KILL','6','python','-IB','-c',bootstrap],{timeout,killSignal:'SIGKILL',maxBuffer:65536},(err,out,stderr)=>{
      const code=err?Number(err.code)||-1:0
      const output=(stderr+'\n'+out).slice(0,8192)
      if(err && code!==1) spawnSync('/Applications/Docker.app/Contents/Resources/bin/docker',['rm','-f',name],{timeout:10000,killSignal:'SIGKILL'})
      const count=suite.match(/    def test_case_/g)?.length
      const kind=err?.killed||[137,143,124].includes(code)?'timeout':
        code!==0&&code!==1?'execution_error':
        !count||!stderr.includes('Ran '+count+' test')?'invalid_test':
        classifyEvidence(stderr,code).verdict
      resolve({kind:kind==='not_reproduced'?'passed':kind,code,output})
    })
    child.stdin?.on('error',()=>{}).end(JSON.stringify([source,suite,policy]))
  })
}
