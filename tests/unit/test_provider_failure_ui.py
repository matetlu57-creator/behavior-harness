"""Safe public failure/diagnosis fields render independently without raw provider text."""

import shutil
import subprocess
from pathlib import Path


def test_provider_failure_diagnosis_and_optional_prompt_editor_are_safe_and_compatible():
    node = shutil.which("node")
    assert node, "Node.js is required by the frontend quality gate"
    script = r"""
const path=require('path');
const esbuild=require(require.resolve('esbuild',{paths:[path.dirname(require.resolve('vite/package.json'))]}));
(async()=>{
 const entry=`import React from'react';import{renderToStaticMarkup}from'react-dom/server';import{GraphRunDetails}from'./src/GraphRunDetails';import{ModelBehaviorPrompts}from'./src/ModelBehaviorPrompts';import{AutonomousAgentPanel}from'./src/AutonomousAgentPanel';
 const check=(ok,message)=>{if(!ok)throw Error(message)};
 const failure={origin:'google_interactions',interaction_id:'fixture-interaction',status:'failed',errors:[{code:'FIXTURE_ERROR',message:'Safe public failure',thought:'HIDDEN_ERROR_THOUGHT'}],call_id:'fixture-failed-call',request_sha256:'request-hash',response_sha256:'response-hash',billing_state:'unknown',thought:'HIDDEN_PROVIDER_THOUGHT',raw_response:'HIDDEN_RAW_RESPONSE'};
 const diagnosis={state:'pending',model:'gemini-3.8-flash',action:null,diagnosis:null,source:{call_id:'diagnostic-call',request_sha256:'diagnostic-request',response_sha256:'diagnostic-response',raw_response:'HIDDEN_DIAG_SOURCE'},raw_response:'HIDDEN_DIAG_RESPONSE',thought:'HIDDEN_DIAG_THOUGHT'};
 const base={id:'fixture-run',workflow_version:'langgraph_behavior_test_v1',state:'outcome_unknown',provider_calls:1,artifacts:[]};
 const render=(r,t=null)=>renderToStaticMarkup(React.createElement(GraphRunDetails,{conversationId:'fixture',run:r,trace:t,downloading:'',onDownload:()=>{throw Error('No download during render')}}));
 const pending=render({...base,provider_failure:failure,agent_diagnosis:diagnosis});
 check(pending.includes('Google供应商失败回执')&&pending.includes('failed')&&pending.includes('FIXTURE_ERROR')&&pending.includes('Safe public failure'),'official failure fields missing');
 check(pending.includes('原调用费用状态')&&pending.includes('未知')&&pending.includes('原未知账本和预留保留'),'failure and billing unknown must be separate facts');
 check(pending.includes('等待诊断')&&!pending.includes('<button'),'pending diagnosis must not create a paid recovery button');
 for(const secret of ['HIDDEN_ERROR_THOUGHT','HIDDEN_PROVIDER_THOUGHT','HIDDEN_RAW_RESPONSE','HIDDEN_DIAG_SOURCE','HIDDEN_DIAG_RESPONSE','HIDDEN_DIAG_THOUGHT'])check(!pending.includes(secret),'raw/opaque field leaked');
 const done=render({...base,provider_failure:failure,agent_diagnosis:{...diagnosis,state:'completed',action:'stop',diagnosis:'Safe diagnostic conclusion',requires_user_action:true}});
 check(done.includes('诊断已完成')&&done.includes('Safe diagnostic conclusion')&&done.includes('需要用户处理'),'completed diagnosis missing');
 check(done.includes('原未知账本和预留保留')&&done.includes('诊断调用编号'),'diagnosis completion must preserve original unknown billing');
 const recoveryFailed=render({...base,agent_diagnosis:{...diagnosis,state:'completed',recovery_status:'failed',recovery_error:'USAGE_SETTLEMENT_CONFLICT'}});
 check(recoveryFailed.includes('诊断已完成')&&recoveryFailed.includes('恢复动作结果')&&recoveryFailed.includes('failed')&&recoveryFailed.includes('USAGE_SETTLEMENT_CONFLICT'),'completed diagnosis must separately show failed recovery status and safe error code');
 for(const[state,label]of [['running','诊断进行中'],['failed','诊断未完成']])check(render({...base,agent_diagnosis:{state,model:'gemini-3.8-flash'}}).includes(label),'diagnosis state missing');
 const trace={run_id:base.id,state:'failed',graph_digest:'graph',config_revision:1,next:[],interrupts:[],nodes:[],model_calls:[],cloud_calls:1,billed_usd:null,compiled:{nodes:[],edges:[]},provider_failure:{...failure,interaction_id:'trace-interaction',billing_state:'known'}};
 const traced=render({...base,provider_failure:failure,agent_diagnosis:diagnosis},trace);
 check(traced.includes('trace-interaction')&&!traced.includes('fixture-interaction'),'trace should provide latest public failure');
 check(traced.includes('已记录估算')&&!traced.includes('原未知账本和预留保留'),'known billing must be independent of failure status');
 const metadata=render({...base,provider_failure:{...failure,origin:'gcs_metadata',interaction_id:null,request_sha256:null,response_sha256:null,billing_state:'not_dispatched',status:'metadata_read_failed'}});
 check(metadata.includes('云端素材核验')&&metadata.includes('尚未派发视频模型生成')&&!metadata.includes('原未知账本和预留保留'),'metadata read must not masquerade as unknown paid generation');
 const legacy=render(base);check(!legacy.includes('Google供应商失败回执')&&!legacy.includes('Gemini故障诊断'),'legacy runs must remain compatible');
 const behaviors=Object.fromEntries(Array.from({length:8},(_,i)=>['fixture-'+i,{display_name:'Fixture '+i,definition:'definition '+i,participant_count:{min:1,max:1},behavior_prompts:{detect:'detect '+i,refine:'refine '+i}}]));
 const profile={system:'user-system',stages:{event_refine:'user-refine',fault_diagnose:'user-fault-template'},behaviors};let changed;
 const oldBehaviors=JSON.stringify(behaviors);
 const editor=ModelBehaviorPrompts({profile,disabled:false,onChange:p=>{changed=p}});
 check(renderToStaticMarkup(editor).includes('故障诊断与恢复提示词'),'optional fault stage not editable');
 const find=v=>{if(Array.isArray(v)){for(const child of v){const x=find(child);if(x)return x}}else if(v&&typeof v==='object'&&v.props){if(v.type==='textarea'&&v.props.value==='user-fault-template')return v;return find(v.props.children)}};
 find(editor).props.onChange({target:{value:'edited-fault-template'}});
 check(changed.stages.fault_diagnose==='edited-fault-template'&&changed.stages.event_refine==='user-refine','fault editor must only update its stage');
 check(changed.behaviors===behaviors&&JSON.stringify(changed.behaviors)===oldBehaviors&&profile.stages.fault_diagnose==='user-fault-template','editing fault text changed eight behavior bodies or original profile');
 const oldProfile={...profile,stages:{event_refine:'user-refine'}};
 const oldEditor=renderToStaticMarkup(React.createElement(ModelBehaviorPrompts,{profile:oldProfile,disabled:false,onChange:()=>{throw Error('must not mutate on render')}}));
 check(!oldEditor.includes('故障诊断与恢复提示词')&&!('fault_diagnose'in oldProfile.stages),'old profile must not be silently migrated');
 let draftRequested=0;
 const draftEditor=ModelBehaviorPrompts({profile:oldProfile,disabled:false,onChange:()=>{throw Error('draft must be loaded through the full-config callback')},onPrepareFaultDraft:()=>{draftRequested++}});
 check(renderToStaticMarkup(draftEditor).includes('补入故障诊断提示词草案'),'missing Flash diagnosis stage should offer draft preparation');
 const findButton=v=>{if(Array.isArray(v)){for(const child of v){const found=findButton(child);if(found)return found}}else if(v&&typeof v==='object'&&v.props){if(v.type==='button')return v;return findButton(v.props.children)}};
 findButton(draftEditor).props.onClick();
 check(draftRequested===1&&!('fault_diagnose'in oldProfile.stages),'draft action must delegate without mutating the profile or publishing');
 const customEditor=renderToStaticMarkup(React.createElement(ModelBehaviorPrompts,{profile,disabled:false,onChange:()=>{},onPrepareFaultDraft:()=>{throw Error('custom text must be retained')}}));
 check(!customEditor.includes('补入故障诊断提示词草案')&&customEditor.includes('user-fault-template'),'existing custom diagnosis text must not be replaced');
 check(customEditor.includes('补入协议恢复提示词草案'),'existing diagnosis should offer only the missing protocol prompt');
 const repairProfile={...profile,stages:{...profile.stages,protocol_repair:'custom-repair-template'}};
 const repairEditor=renderToStaticMarkup(React.createElement(ModelBehaviorPrompts,{profile:repairProfile,disabled:false,onChange:()=>{}}));
 check(repairEditor.includes('custom-repair-template')&&repairEditor.includes('协议检查与模型自主恢复'),'protocol repair prompt must be editable independently');
 const panel=renderToStaticMarkup(React.createElement(AutonomousAgentPanel,{conversationId:'fixture',inputId:'fixture-input',inputReady:true,disabled:false,onRefresh:()=>{}}));
 check(panel.includes('启用Gemini故障诊断与受限恢复')&&panel.includes('type="checkbox" checked=""'),'new page should offer Gemini supervision enabled by default');
 console.log('Safe provider failure, diagnosis and optional prompt UI PASS');`;
 const result=await esbuild.build({stdin:{contents:entry,resolveDir:process.cwd(),loader:'tsx'},bundle:true,write:false,format:'cjs',platform:'node',jsx:'automatic'});
 new Function('require',result.outputFiles[0].text)(require);
})().catch(error=>{console.error(error);process.exitCode=1});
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
    assert "Safe provider failure, diagnosis and optional prompt UI PASS" in result.stdout
