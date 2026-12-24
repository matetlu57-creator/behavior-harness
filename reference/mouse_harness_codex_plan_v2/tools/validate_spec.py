#!/usr/bin/env python3
"""Offline specification checker. No network, model inference, or software-runtime claims.

Only the JSON Schema subset used by this package is checked here. Production
code must implement full provider-aware schema and domain validation.
"""
from pathlib import Path
import argparse
import copy
import hashlib
import json
import math
import re
import sys

BASE = Path(__file__).resolve().parents[1]

def read_json(path):
    return json.loads((BASE / path).read_text(encoding='utf-8'))

def ensure(condition, message):
    if not condition:
        raise ValueError(message)

def validate_shape(data, spec, location='$'):
    names = spec.get('type')
    if isinstance(names, str):
        names = [names]
    if names:
        tests = {
            'null': data is None,
            'boolean': isinstance(data, bool),
            'integer': isinstance(data, int) and not isinstance(data, bool),
            'number': isinstance(data, (int, float)) and not isinstance(data, bool) and math.isfinite(data),
            'string': isinstance(data, str),
            'array': isinstance(data, list),
            'object': isinstance(data, dict),
        }
        ensure(any(tests.get(n, False) for n in names), f'{location}: unexpected type')
    if 'enum' in spec:
        ensure(data in spec['enum'], f'{location}: invalid enum')
    if 'const' in spec:
        ensure(data == spec['const'], f'{location}: invalid const')
    if isinstance(data, dict):
        props = spec.get('properties', {})
        for key in spec.get('required', []):
            ensure(key in data, f'{location}: missing {key}')
        if spec.get('additionalProperties') is False:
            ensure(not(set(data)-set(props)), f'{location}: unexpected fields')
        for key,value in data.items():
            if key in props:
                validate_shape(value, props[key], f'{location}.{key}')
    if isinstance(data, list) and 'items' in spec:
        for index,value in enumerate(data):
            validate_shape(value, spec['items'], f'{location}[{index}]')

def validate_workflow(wf, registry):
    definitions = {x['type']:x for x in registry['registry']}
    nodes = {x['id']:x for x in wf['nodes']}
    ensure(len(nodes)==len(wf['nodes']), 'duplicate node id')
    ensure(wf['entry'] in nodes, 'missing entry')
    ensure(wf['execution_scope']=='one_identity_scope', 'must use scoped graph')
    ensure(wf['driver']['outside_scope_graph'], 'scope queue must be separate')
    for node in nodes.values():
        ensure(node['type'] in definitions, 'unregistered node type')
    routes = {}
    for edge in wf['edges']:
        ensure(edge['source'] in nodes and edge['target'] in nodes, 'dangling edge')
        allowed = definitions[nodes[edge['source']]['type']]['outcomes']
        ensure(edge['outcome'] in allowed, 'invalid outcome')
        key=(edge['source'], edge['outcome'])
        ensure(key not in routes, 'ambiguous outcome routing')
        routes[key]=edge['target']
    for node in nodes.values():
        for outcome in definitions[node['type']]['outcomes']:
            ensure((node['id'],outcome) in routes, 'missing outcome routing')
    seen=set(); queue=[wf['entry']]
    while queue:
        current=queue.pop()
        if current in seen: continue
        seen.add(current)
        queue.extend(e['target'] for e in wf['edges'] if e['source']==current)
    ensure(set(nodes)==seen, 'unreachable nodes')
    for key in ['max_model_calls_per_scope','max_refinement_rounds','max_total_attempts_per_logical_request','max_graph_transitions_per_scope']:
        ensure(isinstance(wf['limits'][key],int) and wf['limits'][key]>0, f'bad limit {key}')
    guards={'immutable_input','budget_reservation','evidence_identity_ack','identity_revision_match','no_unknown_to_negative','legacy_contract_before_export'}
    ensure(guards.issubset(wf['system_guards']), 'missing mandatory guard')
    resume=wf['resume_semantics']
    ensure(resume['pending_stage_owned_by_controller'] and resume['model_resume_stage_is_advisory'], 'model cannot own continuation')
    ensure(resume['identity_subflow_preserves_original_continuation'], 'identity subflow loses continuation')
    ensure(set(resume['continuation_stage_enum'])=={'behavior','refine','export'}, 'invalid resume stage')
    for stage in resume['continuation_stage_enum']:
        ensure(('resume_dispatch',stage) in routes, 'unroutable continuation')
    for node in nodes.values():
        prompt=node.get('settings',{}).get('prompt_file')
        if prompt:
            p=(BASE/prompt).resolve()
            ensure(p.is_relative_to(BASE.resolve()) and p.is_file(), 'bad prompt path')

def validate_identity(value, manifest, units):
    validate_shape(value, read_json('contracts/identity_result.schema.json'))
    for key in ['input_revision','identity_scope_id','evidence_revision']:
        ensure(value[key]==manifest[key], f'identity mismatch {key}')
    by_obs={x['observation_id']:x for x in units['observations']}
    by_unit={x['unit_id']:x for x in units['units']}
    evidence={x['evidence_id'] for x in manifest['items']}
    ensure(set(value['acknowledged_evidence_ids']).issubset(evidence), 'ack claims nonexistent evidence')
    assigned={}; frame_local=set()
    for row in value['assignments']:
        ensure(row['unit_id'] in by_unit, 'unknown unit')
        ensure(row['start_source_frame']<row['end_source_frame_exclusive'], 'reversed identity range')
        ensure(set(row['evidence_ids']).issubset(evidence) and row['evidence_ids'], 'unknown identity evidence')
        members=[by_obs[o] for o in by_unit[row['unit_id']]['observation_ids'] if row['start_source_frame']<=by_obs[o]['source_frame']<row['end_source_frame_exclusive']]
        ensure(members, 'empty assignment range')
        for obs in members:
            ensure(obs['observation_id'] not in assigned, 'duplicate observation assignment')
            assigned[obs['observation_id']]=row['status']
            if row['status']=='assigned':
                ensure(isinstance(row['local_mouse_id'],int) and row['local_mouse_id']>0, 'assigned id missing')
                token=(obs['source_frame'],row['local_mouse_id'])
                ensure(token not in frame_local, 'same frame same identity twice')
                frame_local.add(token)
                ensure(row['duplicate_of_observation_id'] is None, 'assigned has duplicate target')
            else:
                ensure(row['local_mouse_id'] is None, 'non-assigned status has identity')
            if row['status']=='duplicate':
                canonical=by_obs.get(row['duplicate_of_observation_id'])
                ensure(canonical is not None and canonical['source_frame']==obs['source_frame'], 'bad duplicate target')
                ensure(canonical['observation_id']!=obs['observation_id'], 'self duplicate')
    if value['decision']=='resolved':
        ensure(set(value['acknowledged_evidence_ids'])==evidence, 'full fixture identity missing evidence ack')
        ensure(set(assigned)==set(by_obs), 'resolved identity misses observations')
        ensure(all(v in ['assigned','duplicate'] for v in assigned.values()), 'unknown cannot be fully resolved')

def validate_behavior(value, manifest, identity, ack):
    validate_shape(value, read_json('contracts/behavior_result.schema.json'))
    for key in ['input_revision','identity_scope_id','evidence_revision']:
        ensure(value[key]==manifest[key]==ack[key], f'behavior mismatch {key}')
    ensure(value['identity_revision']==ack['identity_revision'], 'stale identity revision')
    validate_ack_group(ack, manifest)
    evidence={x['evidence_id'] for x in manifest['items']}
    ids={x['local_mouse_id'] for x in identity['assignments'] if x['status']=='assigned'}
    begin,end=manifest['source_range']['start_frame'],manifest['source_range']['end_frame_exclusive']
    for event in value['events']:
        ensure(event['behavior_id']==value['target_behavior_id'], 'wrong behavior category')
        s,e=event['start_source_frame'],event['end_source_frame_exclusive']
        ensure(begin<=s<e<=end, 'out of scope event')
        ensure(event['onset_lower_source_frame']<=s<=event['onset_upper_source_frame'], 'invalid onset bracket')
        ensure(event['offset_lower_source_frame']<=e<=event['offset_upper_source_frame'], 'invalid offset bracket')
        ensure(begin<=event['onset_lower_source_frame'] and event['offset_upper_source_frame']<=end, 'uncertainty bracket out of scope')
        ensure(event['participants'] and all(p['local_mouse_id'] in ids for p in event['participants']), 'unknown participant')
        ensure(event['evidence_ids'] and set(event['evidence_ids']).issubset(evidence), 'unknown event evidence')
    if value['decision']=='no_event_observed':
        ensure(not value['events'], 'negative with positive events')
        ensure(value['coverage_status']=='sufficient_for_requested_policy', 'negative with insufficient policy coverage')
    for request in value['evidence_requests']:
        ensure(begin<=request['start_source_frame']<request['end_source_frame_exclusive']<=end, 'demo evidence request exceeds demo source')
        ensure(request['resume_stage'] in ['behavior','refine','export'], 'invalid resume stage')

def validate_ack_group(ack, manifest):
    required={x['evidence_id'] for x in manifest['items']}
    ensure(set(ack['required_evidence_ids'])==required,'required evidence set altered')
    ensure(set(ack['confirmed_evidence_ids']).issubset(required),'ack unknown evidence')
    ensure(ack['group_complete'] and set(ack['confirmed_evidence_ids'])==required,'partial packet set cannot confirm group')

def behavior_outcome(value, negative_policy_validated=False):
    if value['decision']=='identity_issue':return 'identity_issue'
    if value['decision']=='unresolved':return 'unresolved'
    needs_more=(value['decision']=='needs_evidence' or value['evidence_requests'] or value['coverage_status']=='insufficient' or any(e['status']=='provisional' for e in value['events']))
    if needs_more:return 'needs_evidence' if value['evidence_requests'] else 'unresolved'
    if value['decision']=='events' and value['events'] and all(e['status']=='resolved' for e in value['events']):return 'resolved'
    if value['decision']=='no_event_observed' and not value['events']:
        return 'reviewed_no_event' if negative_policy_validated else 'reviewed_limited'
    return 'unresolved'

def validate_sampling(profile, model):
    ensure(profile['new_frame_or_roi_requires_identity_ack'], 'missing new evidence guard')
    ensure(profile['same_time_range_is_not_identity_ack'] is True, 'time range used as ack')
    ensure(not profile['frame_interpolation'], 'interpolated evidence')
    ensure(profile['count_all_image_parts_including_roi_global_and_anchors'], 'image part undercount')
    for level in profile['levels']:
        ensure(level['fps']>0, 'bad fps')
        if level['media']=='native_video_static':
            ensure(level['fps']<=model['generate_content_static_video_fps_cap_snapshot'], 'native fps exceeds verified cap')
    dense=next(x for x in profile['levels'] if x['id']=='boundary')
    ensure(dense['media']=='image_sequence', 'dense evidence must be explicit images')

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report',type=Path)
    parser.add_argument('--require-report',action='store_true')
    args=parser.parse_args()
    results=[]
    def check(name,fn):
        try:
            fn(); results.append({'name':name,'status':'passed'})
        except Exception as exc:
            results.append({'name':name,'status':'failed','detail':str(exc)})
    def reject(name,fn):
        def run():
            try: fn()
            except (ValueError,KeyError,TypeError):return
            raise ValueError('invalid specimen was accepted')
        check(name,run)

    all_json=list(BASE.rglob('*.json'))
    check('all_json_parse',lambda:[json.loads(x.read_text(encoding='utf-8')) for x in all_json])
    required=['START_HERE.txt','CODEX_START_PROMPT.txt','CODEX_EXECUTION_PLAN.txt','新手操作指南.txt','docs/TECHNICAL_SPEC.txt','docs/IMPLEMENTATION_CONTRACTS.txt']
    check('required_documents',lambda:[ensure((BASE/x).is_file(),x) for x in required])
    plan=(BASE/'CODEX_EXECUTION_PLAN.txt').read_text(encoding='utf-8')
    check('nine_development_phases',lambda:ensure(all(f'P{i}：' in plan for i in range(9)),'P0-P8 not present'))
    project=read_json('configs/project.template.json'); budget=read_json('configs/budget_profile.json')
    model=read_json('configs/model_profile.json'); sampling=read_json('configs/sampling_profile.json')
    export=read_json('configs/export_profile.json')
    check('safe_offline_defaults',lambda:ensure(project['mode']=='mock' and not project['live_enabled'] and not budget['live_dispatch_allowed'] and budget['job_budget_usd'] is None,'live defaults enabled'))
    check('budget_and_retry_limits',lambda:ensure(budget['max_inflight_model_calls']==1 and budget['max_total_attempts_per_logical_request']<=2 and budget['probe_calls_count_toward_budget'],'bad default budget guards'))
    check('probe_bootstrap',lambda:ensure(model['capability_probe_stages']==['local_schema_and_account_metadata','budgeted_live_probe','production_enablement'] and budget['production_requires_capability_probe_passed'],'probe bootstrapping missing'))
    check('no_implicit_agent_calls',lambda:ensure(not model['automatic_function_calling'] and not model['automatic_continuation'] and not model['model_auto_upgrade'] and not model['tools'],'implicit model calls enabled'))
    check('sampling_policy',lambda:validate_sampling(sampling,model))
    bad=copy.deepcopy(sampling);bad['levels'][-1]['media']='native_video_static'
    reject('reject_native_video_30fps',lambda:validate_sampling(bad,model))
    check('legacy_export_awaits_binding',lambda:ensure(export['adapter_status']=='requires_consumer_binding' and export['annotation']['auto_confidence_value'] is None and export['annotation']['confidence_type']=='string','pretends bound AI contract'))
    check('clip_identity_and_spacing',lambda:ensure(export['all_retained_detections_identity_required'] and export['retain_all_events'] and export['spacing_applies_to_display_only'] and export['spacing_reference']=='end_to_start','bad export default'))
    wf=read_json('workflows/default.workflow.json');reg=read_json('workflows/node_registry.json')
    check('workflow_routes_and_guards',lambda:validate_workflow(wf,reg))
    badwf=copy.deepcopy(wf);badwf['system_guards'].remove('budget_reservation')
    reject('reject_removed_budget_guard',lambda:validate_workflow(badwf,reg))
    badwf2=copy.deepcopy(wf);badwf2['edges'][0]['target']='nonexistent'
    reject('reject_dangling_edge',lambda:validate_workflow(badwf2,reg))
    badwf3=copy.deepcopy(wf);badwf3['resume_semantics']['continuation_stage_enum'].append('identity')
    reject('reject_unroutable_identity_continuation',lambda:validate_workflow(badwf3,reg))
    variables=read_json('prompts/PROMPT_VARIABLES.json')['variables']
    def prompts():
        for path in (BASE/'prompts').glob('*.txt'):
            content=path.read_text(encoding='utf-8')
            ensure(len(content)>100,f'empty prompt {path.name}')
            for v in re.findall(r'\{\{([A-Za-z0-9_]+)\}\}',content):
                ensure(v in variables,f'unknown variable {v}')
    check('prompt_templates_and_variables',prompts)
    manifest=read_json('contracts/evidence_manifest.example.json')
    units=read_json('contracts/observation_units.example.json')
    identity=read_json('contracts/identity_result.example.json')
    behavior=read_json('contracts/behavior_result.example.json')
    ack=read_json('contracts/identity_ack.example.json')
    check('identity_schema_and_cross_references',lambda:validate_identity(identity,manifest,units))
    check('behavior_schema_and_cross_references',lambda:validate_behavior(behavior,manifest,identity,ack))
    check('provisional_result_routes_to_evidence',lambda:ensure(behavior_outcome(behavior)=='needs_evidence','provisional exported'))
    noevent=copy.deepcopy(behavior);noevent.update({'decision':'no_event_observed','events':[],'evidence_requests':[]})
    check('limited_review_not_reliable_negative',lambda:ensure(behavior_outcome(noevent)=='reviewed_limited','limited review became reliable negative'))
    partial=copy.deepcopy(ack);partial['confirmed_evidence_ids'].pop()
    reject('reject_partial_packet_group_ack',lambda:validate_ack_group(partial,manifest))
    badpacket=copy.deepcopy(identity);badpacket['acknowledged_evidence_ids'].pop()
    reject('reject_incomplete_full_scope_evidence_ack',lambda:validate_identity(badpacket,manifest,units))
    check('long_event_export_intersection',lambda:ensure((max(100,200)-200,min(400,350)-200)==(0,150),'long event local range error'))
    check('output_time_origin_policy',lambda:ensure(export['rebase_output_pts_to_zero'] and export['preserve_inter_frame_deltas'],'output clock policy missing'))
    check('example_media_honesty',lambda:ensure(manifest['example_only'] and not manifest['media_files_included'] and units['example_only'] and ack['example_only'],'examples presented as real media'))
    badid=copy.deepcopy(identity);badid['assignments'][0]['status']='merged'
    reject('reject_merged_with_single_identity',lambda:validate_identity(badid,manifest,units))
    badid2=copy.deepcopy(identity);badid2['assignments'][1]['local_mouse_id']=1
    reject('reject_same_frame_identity_collision',lambda:validate_identity(badid2,manifest,units))
    badid3=copy.deepcopy(identity);badid3['assignments'].pop()
    reject('reject_incomplete_resolved_identity',lambda:validate_identity(badid3,manifest,units))
    badid4=copy.deepcopy(identity);badid4['evidence_revision']='stale'
    reject('reject_stale_identity_evidence',lambda:validate_identity(badid4,manifest,units))
    badbeh=copy.deepcopy(behavior);badbeh['events'][0]['participants'][0]['local_mouse_id']=999
    reject('reject_unknown_behavior_participant',lambda:validate_behavior(badbeh,manifest,identity,ack))
    badbeh2=copy.deepcopy(behavior);badbeh2['identity_revision']='stale'
    reject('reject_stale_behavior_identity',lambda:validate_behavior(badbeh2,manifest,identity,ack))
    badbeh3=copy.deepcopy(behavior);badbeh3['events'][0]['end_source_frame_exclusive']=99999
    reject('reject_out_of_scope_boundary',lambda:validate_behavior(badbeh3,manifest,identity,ack))
    badbeh4=copy.deepcopy(behavior);badbeh4['decision']='no_event_observed'
    reject('reject_negative_with_events',lambda:validate_behavior(badbeh4,manifest,identity,ack))
    badbeh5=copy.deepcopy(behavior);badbeh5['events'][0]['behavior_id']='Chase'
    reject('reject_wrong_target_behavior',lambda:validate_behavior(badbeh5,manifest,identity,ack))
    annotation=read_json('fixtures/legacy_samples/annotation.json');metadata=read_json('fixtures/legacy_samples/metadata.json');tracks=read_json('fixtures/legacy_samples/tracks.json')
    detections=[d for frame in tracks for d in frame['detections']]
    check('legacy_sample_counts',lambda:ensure(len(tracks)==40 and len(detections)==356 and len({d['track_id'] for d in detections})==9,'wrong sample statistics'))
    check('legacy_annotation_types',lambda:ensure(len(annotation)==9 and isinstance(annotation['confidence'],str) and all(isinstance(i,int) for i in annotation['mouse_ids']),'changed annotation shape'))
    check('legacy_pose_actual_order',lambda:ensure(metadata['pose']['keypoint_names']==['nose','right_ear','left_ear','base_of_neck','left_hip','right_hip','base_of_tail'] and all(len(d['keypoints'])==7 and all(len(k)==3 for k in d['keypoints']) for d in detections),'wrong keypoint interpretation'))
    def source_mapping():
        ensure(metadata['source']['start_frame']==5197 and metadata['source']['end_frame']==5236,'source mismatch')
        for n,frame in enumerate(tracks):
            ensure(frame['frame']==n and frame['original_clip_frame']==n+19,'noncontiguous frame')
            ensure(5197+frame['frame']==5178+frame['original_clip_frame'],'double offset')
        ensure(annotation['frame_range']=={'start':0,'end':39},'inclusive end mismatch')
        ensure(math.isclose(annotation['time_range']['end'],40/metadata['clip']['fps'],abs_tol=1e-9),'exclusive time mismatch')
        ensure(not(BASE/'fixtures/legacy_samples/clip.mp4').exists(),'unexpected real sample video')
    check('legacy_source_frames_and_time',source_mapping)
    check('media_volume_example',lambda:ensure(1800+1800+540==4140 and math.isclose(1-4140/18000,.77),'wrong arithmetic'))
    check('acceptance_coverage',lambda:ensure(len(read_json('acceptance/ACCEPTANCE_CASES.json')['cases'])==36,'missing acceptance cases'))
    if args.require_report:
        check('report_and_diagrams_present',lambda:[ensure((BASE/p).is_file(),p) for p in ['技术方案报告.docx','diagrams/architecture.png','diagrams/architecture.svg','diagrams/workflow.svg']])
    failed=[x for x in results if x['status']=='failed']
    report={'package':'mouse_harness_codex_plan_v2','validation_kind':'offline_specification_and_fixture_checks','passed':len(results)-len(failed),'failed':len(failed),'checks':results,'paid_api_calls':0,'application_runtime_implemented':False,'real_video_accuracy_evaluated':False,'windows_app_tested':False,'ubuntu_app_tested':False,'limitations':['检查器只实现本包所用Schema子集，不是生产模型适配器','模型、界面、LangGraph编译器与导出程序仍由Codex开发','当前格式样例没有配套视频','自动导出状态枚举需下游消费者绑定']}
    if args.report:
        path=args.report.resolve();path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({'passed':report['passed'],'failed':report['failed'],'paid_api_calls':0,'kind':report['validation_kind'],'failures':failed},ensure_ascii=False,indent=2))
    return 1 if failed else 0

if __name__=='__main__':
    sys.exit(main())
