"""Read-only Blender checks. Run in a separate background process, see references/checks.md."""
import argparse
from array import array
import hashlib
import json
import math
from pathlib import Path
import sys

import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree


def open_layer(path, name):
    if not path.is_file():
        raise FileNotFoundError(path)
    result = bpy.ops.wm.open_mainfile(filepath=str(path.resolve()), load_ui=False, use_scripts=False)
    if 'FINISHED' not in result or not path.samefile(bpy.data.filepath):
        raise RuntimeError(f"Файл не открылся — {path}")
    ctx = bpy.context
    scene = ctx.scene
    if name:
        ctx.window.view_layer = scene.view_layers[name]
    ctx.view_layer.update()
    units = scene.unit_settings
    if units.system != 'METRIC':
        raise ValueError(f"{path.name} — для проверки в мм нужна метрическая система")
    return ctx.view_layer, ctx.evaluated_depsgraph_get(), 1000.0 * units.scale_length


def selection(layer, config):
    """Match mesh objects by exact name, including nested collections on this layer."""
    if not isinstance(config, dict) or set(config) - {'objects', 'collections'}:
        raise ValueError(f"Недопустимый набор объектов {config!r}")
    found = {}
    for kind, names in config.items():
        if not isinstance(names, list):
            raise ValueError(f"{kind} должен быть списком")
        for name in names:
            if kind == 'collections':
                candidates = bpy.data.collections[name].all_objects
            else:
                candidates = [layer.objects[name]]
            meshes = {o.name: o for o in candidates
                      if o.type == 'MESH' and layer.objects.get(o.name) == o}
            if not meshes:
                raise ValueError(f"В слое {layer.name} нет сеток для {name}")
            found.update(meshes)
    if not found:
        raise ValueError("Набор сеток пуст")
    return found


def geometry(obj, dg, evaluated):
    world = obj.evaluated_get(dg)
    return (world.data if evaluated else obj.data), world.matrix_world.copy()


def fingerprint(obj, dg, evaluated):
    mesh, matrix = geometry(obj, dg, evaluated)
    digest = hashlib.sha256()
    for elements, attr, dtype, width in (
        (mesh.vertices, 'co', 'f', 3), (mesh.edges, 'vertices', 'i', 2),
        (mesh.loops, 'vertex_index', 'i', 1), (mesh.polygons, 'loop_total', 'i', 1)
    ):
        data = array(dtype, [0]) * (width * len(elements))
        elements.foreach_get(attr, data)
        digest.update(len(data).to_bytes(8, 'little'))
        digest.update(data)
    return tuple(value for row in matrix for value in row), digest.digest()


def snapshot(args):
    layer, dg, scale = open_layer(args.baseline, args.layer)
    if args.protect:
        objects = selection(layer, {'collections': args.protect})
    else:
        objects = {o.name: o for o in layer.objects if o.type == 'MESH'}
    if not objects:
        raise ValueError("В исходном слое нет сеток")
    return (layer.name, scale, bpy.context.scene.frame_current,
            {n: fingerprint(o, dg, args.evaluated) for n, o in objects.items()})


def compare(layer, dg, scale, original, args):
    layer_name, old_scale, frame, reference = original
    current = selection(layer, {'collections': args.protect}) if args.protect else layer.objects
    missing, moved, changed = [], [], []
    for name, (transform, digest) in reference.items():
        obj = current.get(name)
        if obj is None or obj.type != 'MESH':
            missing.append(name)
            continue
        new_transform, new_digest = fingerprint(obj, dg, args.evaluated)
        if transform != new_transform:
            moved.append(name)
        if digest != new_digest:
            changed.append(name)
    return dict(baseline=str(args.baseline), layer=layer_name, frame=frame, mesh_count=len(reference),
                scale_changed=scale != old_scale, missing=missing, transform_changed=moved,
                mesh_changed=changed, passed=not (missing or moved or changed or scale != old_scale))


def surface(objects, dg, scale, evaluated):
    vertices, faces = [], []
    for obj in objects.values():
        mesh, matrix = geometry(obj, dg, evaluated)
        offset = len(vertices)
        vertices.extend((matrix @ p.co) * scale for p in mesh.vertices)
        faces.extend(tuple(offset + i for i in p.vertices) for p in mesh.polygons)
    if not faces or not all(math.isfinite(x) for v in vertices for x in v):
        raise ValueError("Группа без граней или с некорректными координатами")
    return vertices, BVHTree.FromPolygons(vertices, faces)


def vector3(value):
    if not isinstance(value, list) or len(value) != 3 or not all(math.isfinite(x) for x in value):
        raise ValueError(f"Ожидались три конечных числа, получено {value!r}")
    return Vector(value)


def measure(check, group):
    vertices, tree = group
    axis = check['axis']
    if isinstance(axis, str):
        axis = {'X': [1, 0, 0], 'Y': [0, 1, 0], 'Z': [0, 0, 1]}[axis]
    direction = vector3(axis)
    if direction.length < 1e-10:
        raise ValueError("Нулевое направление")
    direction.normalize()
    kind = check['kind']
    if kind in ('min', 'max'):
        bound = min if kind == 'min' else max
        return bound(v.dot(direction) for v in vertices), []
    if kind != 'span':
        raise ValueError(f"Неизвестный тип измерения {kind}")
    origin = vector3(check['point_mm'])
    distances = []
    hits = []
    for sign in (-1, 1):
        location, _, _, distance = tree.ray_cast(origin, direction * sign)
        if location is None or distance <= 0:
            raise ValueError(f"Луч {sign:+d} не встретил грань или точка лежит на грани")
        distances.append(distance)
        hits.append(list(location))
    return sum(distances), hits


def inspect(spec, layer, dg, scale, evaluated):
    checks = spec['checks']
    if not isinstance(checks, list) or not checks:
        raise ValueError("Ожидался непустой список checks")
    cache, results = {}, []
    for check in checks:
        name, source = check['name'], check['source']
        goal, tol = check['expected_mm'], check['tolerance_mm']
        if not (name and source and math.isfinite(goal) and math.isfinite(tol) and tol >= 0):
            raise ValueError(f"Проверь имя, источник, размер и допуск — {check!r}")
        result = dict(check, passed=False)
        key = check['group']
        try:
            if key not in cache:
                meshes = selection(layer, spec['groups'][key])
                cache[key] = surface(meshes, dg, scale, evaluated)
            actual, hits = measure(check, cache[key])
            error = abs(actual - goal)
            result.update(actual_mm=actual, abs_error_mm=error, passed=error <= tol)
            if hits:
                result['hits_mm'] = hits
        except (ValueError, KeyError) as exc:
            result['error'] = str(exc)
        results.append(result)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('model', type=Path)
    parser.add_argument('--layer')
    parser.add_argument('--spec', type=Path)
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--protect', action='append', metavar='COLLECTION')
    parser.add_argument('--evaluated', action='store_true')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args(sys.argv[sys.argv.index('--') + 1:])
    if not args.spec and not args.baseline:
        raise ValueError("Укажи --spec или --baseline")
    if args.protect and not args.baseline:
        raise ValueError("--protect применяется с --baseline")
    if args.report and args.report.exists():
        raise FileExistsError(f"Для протокола нужен новый путь — {args.report}")
    if args.baseline and args.model.samefile(args.baseline):
        raise ValueError("Для сравнения нужны два разных файла")
    original = snapshot(args) if args.baseline else None
    layer, dg, scale = open_layer(args.model, args.layer or (original[0] if original else None))
    report = dict(model=str(args.model), scene=bpy.context.scene.name, layer=layer.name,
                  frame=bpy.context.scene.frame_current, evaluated=args.evaluated, mm_per_unit=scale)
    if original:
        report['comparison'] = compare(layer, dg, scale, original, args)
    if args.spec:
        spec = json.loads(args.spec.read_text(encoding='utf-8-sig'))
        report['checks'] = inspect(spec, layer, dg, scale, args.evaluated)
    report['passed'] = (report.get('comparison', {}).get('passed', True)
                        and all(c['passed'] for c in report.get('checks', [])))
    payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    if args.report:
        with args.report.open('x', encoding='utf-8') as out:
            out.write(payload + '\n')
        print(args.report, 'OK' if report['passed'] else 'FAIL', flush=True)
    else:
        print(payload, flush=True)
    if not report['passed']:
        raise RuntimeError("Обнаружены расхождения. Подробности в протоколе.")


if __name__ == '__main__':
    main()
