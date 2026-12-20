"""Verify shared block dependencies and restore with real Rhino 8.36 reopens."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

from test_temp import managed_temp_dir

from verify_exp01 import CLI, ROOT, require, run, sha256


SAMPLES = ROOT / '数据' / 'public' / 'exp02_shared_block'
EXPECTED_HASHES = {
    'V1.3dm': '5b7ad0843473cf8130a7626865ede4a4327a9313cded8484a21157f93779eda8',
    'V2_instance_move.3dm': '72d8223990a18e9b9ecbb30f88b11335b8b92c595b862d2c7fca7d0b16393685',
    'V2_shared_def_edit.3dm': '8a51070e21c4e7d3f0214cd6b5c67409dbd72f3fdb6730e29e47e3897e179781',
    'V2_def_renamed.3dm': '53829a016c3c7a5d1f5f7682bee7d6757b401a53b4da8c9cb78ffa18b64506da',
}
SESSION = '\n'.join(Path(__file__).with_name(f'rhino_exp0{number}_session.py').read_text(encoding='utf-8')
                    for number in (1, 2))


def measure_active(port, paths, evidence):
    request = {'action': 'measure', 'paths': [str(path) for path in paths], 'result_path': str(evidence)}
    dispatch_error = None
    try:
        run(port, SESSION, request)
    except RuntimeError as exc:
        if '10054' not in str(exc) and 'closed connection' not in str(exc):
            raise
        dispatch_error = str(exc)
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline and not evidence.exists():
        time.sleep(0.2)
    require(evidence.exists(), f'Rhino 未写入活动文档证据 {dispatch_error or ""}')
    payload = json.loads(evidence.read_text(encoding='utf-8'))
    require(payload['ok'], payload.get('error'))
    return payload['result']


def named_dependency(result, name):
    return next(row for row in result['block_dependencies'] if (row['old'] or row['new'])['name'] == name)


def verify(port, output):
    output.mkdir(parents=True, exist_ok=True)
    require(not any(output.iterdir()), f'复验输出目录必须为空 {output}')
    v1, moved, shared, renamed = (SAMPLES / name for name in EXPECTED_HASHES)
    before = {name: sha256(SAMPLES / name) for name in EXPECTED_HASHES}
    require(before == EXPECTED_HASHES, '源样本 SHA-256 与初始记录不符')
    commands = {}

    def cli(label, action, target, *options, expected=0, layer='立面'):
        command = [sys.executable, '-B', str(CLI), '--port', str(port), action,
                   str(v1), str(target), '--layer', layer, *map(str, options)]
        proc = subprocess.run(command, encoding='utf-8', capture_output=True, check=False)
        print(f'{label} [{proc.returncode}]', flush=True)
        require(proc.returncode == expected, f'{label}\n{proc.stderr}\n{proc.stdout}')
        result = json.loads(proc.stdout) if expected == 0 else proc.stderr.strip()
        commands[label] = {'command': command, 'exit_code': proc.returncode, 'result': result}
        return result

    def blocked(label, target, *reasons):
        preview = cli(f'preview_{label}', 'restore', target, '--preview')
        path = output / f'blocked_{label}.3dm'
        require(not preview['can_execute'] and not path.exists(), label)
        error = cli(f'blocked_{label}', 'restore', target, '--output', path, expected=1)
        for reason in reasons:
            require(reason in error and any(reason in msg for msg in preview['blockers']), reason)
        require(not path.exists(), f'{label} 生成了不应发布的副本')
        return preview

    control = run(port, SESSION, {'action': 'controls', 'source': str(moved), 'directory': str(output)})
    moves = cli('diff_instance_move', 'diff', moved)
    require(moves['counts'] == {'modified': 1, 'unchanged': 2}, '立面实例差异异常')
    row = next(row for row in moves['objects'] if row['status'] == 'modified')
    old_ref, new_ref = row['old'], row['new']
    require(row['changes'] == ['geometry'] and old_ref['name'] == 'Facade_Bracket_1'
            and old_ref['geometry_type'] == new_ref['geometry_type'] == 'InstanceReferenceGeometry'
            and old_ref['parent_idef_id'] == new_ref['parent_idef_id']
            and [new_ref['xform'][i] - old_ref['xform'][i] for i in (3, 7, 11)] == [350, 0, 600],
            '实例平移量、类型或引用异常')
    shared_dependency = named_dependency(moves, 'Shared_Bracket')
    shared_id = shared_dependency['definition_id']
    for side in ('old', 'new'):
        outside = shared_dependency['other_layer_instances'][side]
        require(len(outside) == 1 and outside[0]['layer_path'] == '入口'
                and outside[0]['name'] == 'Entry_Bracket_1' and not outside[0]['indirect'], '层外实例异常')
    entry_id = shared_dependency['other_layer_instances']['new'][0]['object_id']
    require(shared_id == old_ref['parent_idef_id'] and shared_dependency['matched_by_id']
            and not shared_dependency['content_changed'] and not shared_dependency['cross_layer_impact'],
            '移动实例被误判为定义变化')
    preview = cli('preview_instance_move', 'restore', moved, '--preview')
    require(preview['can_execute'] and preview['counts'] == {'replace': 1, 'skip': 2}, '实例移动预览异常')
    moved_restored = output / 'V2_instance_move_restored.3dm'
    saved = cli('restore_instance_move', 'restore', moved, '--output', moved_restored)
    require(saved['verified']['object_ids'][entry_id] == 'other_layer'
            and saved['verified']['object_ids'][row['object_id']] == 'restored_layer'
            and shared_id in saved['verified']['definition_ids'], '发布前重读未验证对象或定义')

    rename_plan = cli('preview_def_renamed', 'restore', renamed, '--preview')
    rename_row = named_dependency(rename_plan, 'Shared_Bracket')
    require(rename_plan['can_execute'] and rename_row['renamed'] and rename_row['matched_by_id']
            and rename_row['definition_id'] == shared_id and not rename_row['content_changed']
            and rename_row['new']['name'] == 'Shared_Renamed', '定义改名追踪异常')
    renamed_restored = output / 'V2_def_renamed_restored.3dm'
    cli('restore_def_renamed', 'restore', renamed, '--output', renamed_restored)

    shared_diff = cli('diff_shared_def_edit', 'diff', shared)
    shared_plan = blocked('shared_def_edit', shared, '共用块定义', 'Shared_Bracket', shared_id, '入口',
                          'Entry_Bracket_1', entry_id)
    edited_row = named_dependency(shared_diff, 'Shared_Bracket')
    require(edited_row == named_dependency(shared_plan, 'Shared_Bracket') and edited_row['matched_by_id']
            and edited_row['content_changed'] and edited_row['cross_layer_impact']
            and edited_row['other_layer_instances'] == shared_dependency['other_layer_instances']
            and shared_diff['counts'] == {'unchanged': 3}, '定义变化与实例变换未正确区分')

    exclusive = output / 'V2_exclusive_def_edit.3dm'
    exclusive_plan = blocked('exclusive_def_edit', exclusive, 'Facade_Only_Fin', '未发现层外实例', '未验证定义重写')
    exclusive_row = named_dependency(exclusive_plan, 'Facade_Only_Fin')
    require(exclusive_row['matched_by_id'] and exclusive_row['content_changed']
            and not exclusive_row['cross_layer_impact']
            and exclusive_row['other_layer_instances'] == {'old': [], 'new': []}, '独占块被误报为跨层变更')
    entry = cli('diff_entry_geometry_probe', 'diff', exclusive, layer='入口')
    require([item['old']['name'] for item in entry['block_dependencies']] == ['Shared_Bracket']
            and {item['old']['name'] for item in entry['objects']}
            == {'Entry_Left_Jamb', 'Entry_Right_Jamb', 'Entry_Bracket_1'}, '定义成员被误认作入口层独立对象')

    nested_plan = blocked('nested', output / 'V2_nested.3dm', '嵌套块', 'Outer_Bracket')
    nested_row = named_dependency(nested_plan, 'Shared_Bracket')
    require(any(ref['name'] == 'Facade_Outer_1' and ref['indirect']
                for ref in nested_row['layer_instances']['new']), '嵌套引用未沿定义链发现')
    missing = blocked('missing_def', output / 'V2_missing_def.3dm', '目标文件缺失同 ID 块定义', 'Facade_Only_Fin')
    require(named_dependency(missing, 'Facade_Only_Fin')['changes'] == ['missing_in_target'], '缺失定义分类异常')
    blocked('group', output / 'V2_group.3dm', '未验证的组')
    blocked('material', output / 'V2_material.3dm', 'Facade_Only_Fin', '图层 入口 的材质在两个版本中不同')
    blocked('user_data', output / 'V2_user_data.3dm', '几何携带用户数据')

    reindexed = output / 'V2_reindexed_defs.3dm'
    reindexed_restored = output / 'V2_reindexed_defs_restored.3dm'
    map_plan = cli('preview_reindexed', 'restore', reindexed, '--preview')
    require(map_plan['can_execute'] and map_plan['counts'] == {'add': 1, 'delete': 1, 'replace': 1, 'skip': 1}
            and map_plan['mapping']['old_index'] == 2 and map_plan['mapping']['target_index'] == 0,
            '旋转、实例增删或层索引映射异常')
    require(all(dep['index_changed'] and dep['matched_by_id'] and not dep['content_changed']
                for dep in map_plan['block_dependencies']), '定义索引重排被误判为内容变化')
    cli('restore_reindexed', 'restore', reindexed, '--output', reindexed_restored)
    for target in (moved_restored, renamed_restored, reindexed_restored):
        round_trip = cli(f'diff_{target.stem}', 'diff', target)
        require(round_trip['counts'] == {'unchanged': 3}
                and all(row['delta_new_minus_old']['bbox_min'] == [0, 0, 0]
                        and row['delta_new_minus_old']['bbox_max'] == [0, 0, 0]
                        for row in round_trip['objects']), f'{target.name} 副本 File3dm 读数异常')

    verify_file3dm(control, shared_id)
    paths = [v1, moved, shared, renamed, moved_restored, renamed_restored,
             exclusive, reindexed, reindexed_restored]
    active = measure_active(port, paths, output / 'active_open.json')
    verify_measurements(active, paths, shared_id)
    after = {name: sha256(SAMPLES / name) for name in EXPECTED_HASHES}
    require(after == before, '验收后源样本 SHA-256 变化')
    report = {'rhino': active['rhino'], 'sources_sha256_before': before, 'sources_sha256_after': after,
              'file3dm_controls': control, 'cli': commands, 'active_open': active}
    (output / 'verification.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'Rhino active opens: {len(paths)}. Verified {len(commands)} CLI commands.')
    print(output / 'verification.json')


def verify_file3dm(control, shared_id):
    raw = control['V2_instance_move']
    for name, layer, index in (('Shared_Bracket', 'Default', 0), ('Facade_Only_Fin', '入口', 1)):
        definition = raw['definitions'][name]
        member, = definition['member_ids']
        obj = raw['objects'][member]
        require(obj['layer'] == layer and obj['layer_index'] == index and obj['is_definition_object']
                and not obj['is_reference'] and not definition['is_reference'], f'File3dm 定义成员归属异常 {name}')
    nested = control['V2_nested']
    member, = nested['definitions']['Outer_Bracket']['member_ids']
    obj = nested['objects'][member]
    require(obj['geometry_type'] == 'InstanceReferenceGeometry' and obj['parent_idef_id'] == shared_id
            and obj['is_definition_object'] and not obj['is_reference'], 'File3dm 嵌套成员探针异常')


def verify_measurements(active, paths, shared_id):
    models = active['models']
    require(active['rhino'].startswith('8.36.') and len(models) == len(paths)
            and len({model['document_serial'] for model in models.values()}) == len(paths), '未实际重开全部文档')
    base, moved, edited, renamed = (models[Path(name).stem] for name in EXPECTED_HASHES)
    shared_names = ('Entry_Bracket_1', 'Facade_Bracket_1')
    base_member = base['definitions']['Shared_Bracket']['members'][0]
    edited_member = edited['definitions']['Shared_Bracket']['members'][0]
    require(base_member['bbox_size'] == [200, 200, 200] and edited_member['bbox_size'] == [450, 200, 200]
            and base_member['is_solid'] and edited_member['is_solid'],
            '共享定义内部 Brep 的尺寸、实体性或身份演化异常')
    fin_name = 'Facade_Only_Fin'
    base_fin = base['definitions'][fin_name]
    exclusive = models['V2_exclusive_def_edit']['definitions'][fin_name]
    require(exclusive['id'] == base_fin['id'] and exclusive['member_ids'] != base_fin['member_ids']
            and base_fin['members'][0]['bbox_size'] == [120, 80, 500]
            and exclusive['members'][0]['bbox_size'] == [250, 80, 500], '独占定义内部 Brep 读数异常')
    for path in paths:
        name = path.stem
        model = models[name]
        require(Path(model['path']).resolve() == path.resolve() and model['units'] == 'Millimeters'
                and model['entry_width_mm'] == (2400 if name == 'V1' else 4000), f'{name} 路径、单位或入口净宽')
        def_name = 'Shared_Renamed' if 'renamed' in name else 'Shared_Bracket'
        definition = model['definitions'][def_name]
        expected_member = edited_member if model is edited else base_member
        require(definition['id'] == shared_id and definition['member_ids'] == [expected_member['id']]
                and definition['members'][0]['layer'] == 'Default', f'{name} 共享定义或成员身份')
        for object_name in shared_names:
            obj = model['objects'][object_name]
            reference = base['objects'][object_name]
            require(obj['id'] == obj['attributes_id'] == reference['id'] and obj['layer_id'] == reference['layer_id']
                    and obj['type'] == 'InstanceObject' and obj['geometry_type'] == 'InstanceReferenceGeometry'
                    and obj['parent_idef_id'] == obj['definition_id'] == shared_id, f'{name} 实例身份 {object_name}')
            require(obj['bbox_size'] == expected_member['bbox_size'],
                    f'{name} 实例外形 {object_name}')

    require(renamed['objects'] == moved['objects'], '改名改变了实例状态')
    facade_name = 'Facade_Bracket_1'
    v1_facade, v2_facade = base['objects'][facade_name], moved['objects'][facade_name]
    require(v1_facade['bbox_min'] == [2300, 0, 3900] and v2_facade['bbox_min'] == [2650, 0, 4500]
            and edited['objects'][facade_name]['xform'] == v1_facade['xform'], '共享实例位移量异常')
    reindexed = models['V2_reindexed_defs']
    require(reindexed['objects'][facade_name]['xform'][0:2] == [0, -1]
            and 'Facade_Fin_1' not in reindexed['objects'] and 'Facade_Bracket_Extra' in reindexed['objects'],
            '旋转和实例增删对照未重开确认')
    for name in ('V2_instance_move_restored', 'V2_def_renamed_restored', 'V2_reindexed_defs_restored'):
        model = models[name]
        is_reindexed = 'reindexed' in name
        require(model['objects'].keys() == base['objects'].keys(), f'{name} 独立对象集合不符')
        for object_name, obj in model['objects'].items():
            reference = (base if object_name.startswith('Facade') else moved)['objects'][object_name]
            expected_index = 0 if is_reindexed and object_name.startswith('Facade') else reference['layer_index']
            require(obj == {**reference, 'layer_index': expected_index}, f'{name} 恢复后对象异常 {object_name}')
        def_name = 'Shared_Renamed' if 'renamed' in name else 'Shared_Bracket'
        require(model['definitions'][def_name]['index'] == int(is_reindexed), f'{name} 目标定义索引异常')


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=10500)
    parser.add_argument('--out-dir', type=Path)
    parser.add_argument('--keep-temp', action='store_true')
    args = parser.parse_args()
    try:
        with managed_temp_dir('verify_exp02', keep=args.keep_temp, output_dir=args.out_dir, rhino_port=args.port) as output:
            verify(args.port, output)
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
