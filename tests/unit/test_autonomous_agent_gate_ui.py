"""Render the real gate component without a browser or any network transport."""

import shutil
import subprocess
from pathlib import Path


def test_only_sdk_generic_human_gate_renders_a_disabled_until_consent_control():
    node = shutil.which("node")
    assert node, "Node.js is required by the frontend quality gate"
    script = r"""
const assert=require('node:assert/strict'),path=require('path');
const esbuild=require(require.resolve('esbuild',{paths:[path.dirname(require.resolve('vite/package.json'))]}));
(async()=>{
 const entry=`import React from 'react';import{renderToStaticMarkup}from'react-dom/server';import{AutonomousAgentGate}from'./src/AutonomousAgentGate';
 const run={id:'synthetic',execution_mode:'vertex_ai',agent_runtime:'google_sdk_interactions_v1',state:'awaiting_confirmation',provider_calls:0,artifacts:[]};
 const trace={run_id:'synthetic',state:'awaiting_confirmation',graph_digest:'a'.repeat(64),interrupts:[{id:'gate',value:{kind:'human_review',message:'synthetic gate',prompt_sha256:'b'.repeat(64)}}]};
 const render=(r,t)=>renderToStaticMarkup(React.createElement(AutonomousAgentGate,{conversationId:'synthetic',run:r,trace:t,disabled:false,onQueued:()=>{throw Error('must never run during render')}}));
 const good=render(run,trace);if(!good.includes('继续本轮Gemini流程')||!good.includes('type="checkbox"')||!/<button[^>]*disabled/.test(good))throw Error('SDK gate must require consent');
 for(const changed of [{...run,agent_runtime:undefined},{...run,state:'outcome_unknown'},{...run,state:'queued'},{...run,cancel_requested:true}])if(render(changed,trace)!=='')throw Error('wrong run rendered gate');
 if(render(run,{...trace,interrupts:[{...trace.interrupts[0],value:{...trace.interrupts[0].value,kind:'human_event_review'}}]})!=='')throw Error('event review must not render generic gate');
 if(render(run,{...trace,run_id:'different-run'})!=='')throw Error('wrong trace rendered gate');
 console.log('SDK human gate UI conditions PASS');`;
 const result=await esbuild.build({stdin:{contents:entry,resolveDir:process.cwd(),loader:'tsx'},bundle:true,write:false,format:'cjs',platform:'node',jsx:'automatic'});
 new Function('require',result.outputFiles[0].text)(require);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    result = subprocess.run(
        [node, "-"],
        input=script,
        cwd=Path(__file__).resolve().parents[2] / "frontend",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SDK human gate UI conditions PASS" in result.stdout
