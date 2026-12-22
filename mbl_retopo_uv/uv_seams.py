# -*- coding: utf-8 -*-
"""Colocación de costuras: esconderlas, enderezarlas y no dejar islas diminutas.

Unfold3D (u3dAutoSeam) decide bien DÓNDE hace falta cortar para desplegar, pero no le importa que
la costura se vea: en las pruebas cruzaba la cara del personaje, iba en zigzag y dejaba islas de
pocas caras. Aquí se parte de sus costuras y:
  1. Cada tramo de costura entre dos cruces se vuelve a trazar por el camino más barato entre los
     mismos extremos. El coste de una arista es su longitud por lo visible que es: los huecos
     (axilas, entrepierna, detrás de las orejas) y la parte de atrás (-Z, Maya mira a +Z) son
     baratos; las zonas expuestas del frente son caras.
  2. Los tramos que acaban en punta (cortes de alivio) pueden mover también su punta.
  3. Las islas con menos del 0,5% del área se cosen a la vecina con la que más borde comparten.
Un cambio solo se acepta si todas las islas siguen siendo discos (característica de Euler 1):
así se pueden desplegar sin solapes, igual que con los cortes originales.
"""

import collections
import heapq
import math

import maya.api.OpenMaya as om
import numpy as np

from .common import dag_path, mesh_shape


def _components(count, a, b):
    """Grupo de cada nodo (el menor índice de su grupo) para `count` nodos unidos por los enlaces (a[i], b[i]).

    Con numpy puro: cada vuelta cuelga la raíz de un grupo de la menor que toca y aplana los árboles. Union-find
    en Python tardaba 13 ms por llamada con 5.000 caras y se llamaba cientos de veces."""
    label = np.arange(count)
    if not len(a):
        return label
    while True:
        la, lb = label[a], label[b]
        low = np.minimum(la, lb)
        new = label.copy()
        np.minimum.at(new, la, low)
        np.minimum.at(new, lb, low)
        while True:
            jump = new[new]
            if np.array_equal(jump, new):
                break
            new = jump
        if np.array_equal(new, label):
            return label
        label = new


# vértices en los que se lanzan rayos de visibilidad como mucho; las mallas más densas comparten rayos por celdas
VISIBILITY_SAMPLES = 20000


class SeamGraph:
    def __init__(self, transform):
        path = dag_path(mesh_shape(transform))
        fn = om.MFnMesh(path)
        self.fn = fn
        self.points = np.array([(p.x, p.y, p.z) for p in fn.getPoints(om.MSpace.kWorld)], dtype=float)
        self.normals = np.array([(n.x, n.y, n.z) for n in fn.getVertexNormals(False, om.MSpace.kWorld)],
                                dtype=float)
        counts, vertices = fn.getVertices()
        self.face_count = len(counts)
        self.edge_v = []
        self.edge_f = []
        it = om.MItMeshEdge(path)
        while not it.isDone():
            self.edge_v.append((it.vertexId(0), it.vertexId(1)))
            self.edge_f.append(tuple(it.getConnectedFaces()))
            it.next()
        self.vertex_edges = [[] for _ in range(len(self.points))]
        for e, (a, b) in enumerate(self.edge_v):
            self.vertex_edges[a].append(e)
            self.vertex_edges[b].append(e)
        self.border = {e for e, faces in enumerate(self.edge_f) if len(faces) == 1}
        self.border_vertices = {v for e in self.border for v in self.edge_v[e]}
        self.length = np.array([np.linalg.norm(self.points[a] - self.points[b]) for a, b in self.edge_v])
        # área de cada cara (normal de Newell / 2)
        counts = np.array(counts, dtype=np.int64)
        flat = np.array(vertices, dtype=np.int64)
        # int64 explícito: en Windows con numpy 1.x np.arange da int32 y (cara * nº de vértices) se desbordaba con
        # mallas de más de ~46.000 caras (índice fuera de rango en searchsorted y claves de esquina mal calculadas)
        face_id = np.repeat(np.arange(self.face_count, dtype=np.int64), counts)
        ends = np.cumsum(counts) - 1
        following = np.arange(len(flat)) + 1
        following[ends] = ends - counts + 1
        newell = np.zeros((self.face_count, 3))
        np.add.at(newell, face_id, np.cross(self.points[flat], self.points[flat[following]]))
        self.face_area = 0.5 * np.linalg.norm(newell, axis=1)
        self.face_normal = newell / np.maximum(2.0 * self.face_area, 1e-30)[:, None]
        center = np.zeros((self.face_count, 3))
        np.add.at(center, face_id, self.points[flat])
        self.face_center = center / counts[:, None]
        self._cost = None
        self.loops = []
        seen = set()
        for v in sorted(self.border_vertices):
            if v not in seen:
                loop = self.border_loop(v)
                seen |= loop
                self.loops.append(loop)

        # tablas de numpy para charts() y all_disks() (la topología no cambia mientras dura el grafo)
        nv, ne = len(self.points), len(self.edge_v)
        self.edge_count = ne
        edge_faces = np.array([len(faces) for faces in self.edge_f], dtype=np.int64)
        first = np.cumsum(edge_faces) - edge_faces
        self.incident_face = np.fromiter((f for faces in self.edge_f for f in faces), dtype=np.int64,
                                         count=int(edge_faces.sum()))
        self.incident_edge = np.repeat(np.arange(ne), edge_faces)
        self.interior_edges = np.nonzero(edge_faces == 2)[0]
        self.interior_first = self.incident_face[first[self.interior_edges]]
        self.interior_second = self.incident_face[first[self.interior_edges] + 1]
        self.edge_ends = np.array(self.edge_v, dtype=np.int64).reshape(-1, 2)
        # nodos del abanico: una (cara, vértice) por esquina. Los abanicos de un vértice son sus caras
        # unidas por aristas sin costura; cada abanico es un vértice en las UVs
        node_keys = np.unique(face_id * nv + flat)
        self.corner_node = np.searchsorted(node_keys, face_id * nv + flat)
        self.corner_count = counts
        self.corner_vertex = flat
        self.node_face = node_keys // nv
        ends_of = self.edge_ends[self.interior_edges]
        self.link_a = np.concatenate([np.searchsorted(node_keys, self.interior_first * nv + ends_of[:, k])
                                      for k in (0, 1)])
        self.link_b = np.concatenate([np.searchsorted(node_keys, self.interior_second * nv + ends_of[:, k])
                                      for k in (0, 1)])
        self.link_edge = np.concatenate([self.interior_edges, self.interior_edges])
        # agujeros del modelo: vértices de cada uno y una cara de su borde
        self.loop_vertices = np.fromiter((v for loop in self.loops for v in loop), dtype=np.int64)
        self.loop_index = np.repeat(np.arange(len(self.loops)), [len(loop) for loop in self.loops])
        self.loop_face = np.array([self.edge_f[next(e for e in self.vertex_edges[next(iter(loop))]
                                                    if e in self.border)][0] for loop in self.loops], dtype=np.int64)
        self._charts_cache = {}
        self._disks_cache = {}
        self._mirror = None
        self._neighbors = {}
        self._cost_list = None

    @property
    def cost(self):
        """Coste de cortar cada arista: longitud x visibilidad. Se calcula al usarlo (lanza rayos)."""
        if self._cost is None:
            vis = self.visibility = self._visibility()
            # coste muy contrastado: una arista expuesta cuesta ~13 veces más que una escondida
            self._cost = self.length * (0.05 + 2.0 * (0.5 * (vis[self.edge_ends[:, 0]] + vis[self.edge_ends[:, 1]])) ** 2)
            self._cost_list = self._cost.tolist()
        return self._cost

    def _visibility_samples(self):
        """(vértices donde se lanzan rayos, índice de su vértice para cada vértice de la malla).

        Hasta VISIBILITY_SAMPLES vértices, cada uno lanza los suyos. En una malla más densa (un retopo de 200.000 caras
        tardaba más de un minuto solo en rayos), los vértices de una misma celda de rejilla que miran al mismo octante
        comparten los de uno: la apertura cambia poco en una celda y la celda se agranda hasta que quedan
        VISIBILITY_SAMPLES grupos como mucho."""
        count = len(self.points)
        if count <= VISIBILITY_SAMPLES:
            everyone = np.arange(count)
            return everyone, everyone
        low = self.points.min(axis=0)
        extent = float((self.points.max(axis=0) - low).max()) or 1.0
        octant = ((self.normals > 0) * np.array([1, 2, 4])).sum(axis=1)
        cell = extent / math.sqrt(VISIBILITY_SAMPLES)
        while True:
            index = np.floor((self.points - low) / cell).astype(np.int64)
            side = index.max(axis=0) + 1
            key = ((index[:, 0] * side[1] + index[:, 1]) * side[2] + index[:, 2]) * 8 + octant
            _, first, owner = np.unique(key, return_index=True, return_inverse=True)
            if len(first) <= VISIBILITY_SAMPLES:
                return first, owner
            cell *= 1.2

    def _visibility(self, ray_count=32):
        """0 = escondido (hueco o detrás), 1 = muy expuesto (frente, convexo)."""
        golden = math.pi * (3.0 - math.sqrt(5.0))
        dirs = []
        for i in range(ray_count * 2):
            y = 1.0 - 2.0 * (i + 0.5) / (ray_count * 2)
            r = math.sqrt(1.0 - y * y)
            dirs.append((math.cos(golden * i) * r, y, math.sin(golden * i) * r))
        dirs = np.array(dirs)
        vectors = [om.MFloatVector(*d) for d in dirs]
        size = float(np.linalg.norm(self.points.max(axis=0) - self.points.min(axis=0))) or 1.0
        eps = size * 1e-4
        accel = self.fn.autoUniformGridParams()
        any_hit = self.fn.anyIntersection
        world = om.MSpace.kWorld
        reps, owner = self._visibility_samples()
        openness = np.ones(len(reps))
        for k, v in enumerate(reps.tolist()):
            p, n = self.points[v], self.normals[v]
            facing = dirs @ n
            use = np.nonzero(facing > 0.05)[0]
            if not len(use):
                continue
            source = om.MFloatPoint(*(p + n * eps))
            free = total = 0.0
            for i, w in zip(use.tolist(), facing[use].tolist()):
                hit = any_hit(source, vectors[i], world, size, False, accelParams=accel)
                total += w
                if hit is None:
                    free += w
            openness[k] = free / total if total else 1.0
        openness = openness[owner]
        front = 0.5 * (1.0 + self.normals[:, 2])  # 1 mirando a +Z (frente), 0 mirando atrás
        return openness * (0.3 + 0.7 * front)

    # ---------------------------------------------------------------- topología de las islas

    def uv_seams(self):
        """Aristas interiores donde las dos caras usan UVs distintos: las costuras que ya existen en la malla."""
        if self.fn.numUVs() == 0:
            return []
        uv_counts, uv_ids = self.fn.getAssignedUVs()
        uv_counts, uv_ids = np.asarray(uv_counts, dtype=np.int64), np.asarray(uv_ids, dtype=np.int64)
        corners = self.corner_count
        first_uv = np.repeat(np.cumsum(uv_counts) - uv_counts, corners)
        first_corner = np.repeat(np.cumsum(corners) - corners, corners)
        position = np.arange(len(self.corner_node)) - first_corner
        # solo las caras con una UV por esquina; en las demás, ninguna (-1)
        complete = np.repeat(uv_counts == corners, corners)
        corner_uv = np.full(len(self.corner_node), -1, dtype=np.int64)
        corner_uv[complete] = uv_ids[(first_uv + position)[complete]]
        node_uv = np.full(len(self.node_face), -1, dtype=np.int64)
        node_uv[self.corner_node] = corner_uv
        differ = node_uv[self.link_a] != node_uv[self.link_b]
        return np.unique(self.link_edge[differ]).tolist()

    def seam_mask(self, seams):
        """Máscara de aristas (bool) con las que son costura."""
        mask = np.zeros(self.edge_count, dtype=bool)
        if len(seams):
            mask[np.fromiter(seams, dtype=np.int64, count=len(seams))] = True
        return mask

    def charts(self, seams):
        """(isla de cada cara, nº de islas) cortando por `seams` y por los bordes. La isla de cada cara es un
        array de numpy que no hay que modificar: el resultado se guarda para las siguientes llamadas con las
        mismas costuras (reroute_slits y optimize_seams lo pedían cientos de veces seguidas)."""
        return self._charts(self.seam_mask(seams))

    def _charts(self, mask):
        key = mask.tobytes()
        found = self._charts_cache.get(key)
        if found is None:
            free = ~mask[self.interior_edges]
            label = _components(self.face_count, self.interior_first[free], self.interior_second[free])
            # las islas se numeran por su primera cara, como al recorrer las caras en orden
            roots, chart = np.unique(label, return_inverse=True)
            found = (chart, len(roots))
            if len(self._charts_cache) >= 32:
                self._charts_cache.clear()
            self._charts_cache[key] = found
        return found

    # nº de islas que no son disco que all_disks deja pasar (las que ya venían así y son diminutas)
    tolerated = 0
    # costuras fijas (bordes entre materiales): optimize_seams y symmetrize_seams no las mueven ni las quitan
    fixed = frozenset()
    TINY_CHART_FACES = 8

    def tiny_non_disks(self, seams):
        """Nº de islas que no son disco si todas son diminutas (pocas caras); None si alguna es grande."""
        self.all_disks(seams)
        chart, _ = self.charts(seams)
        sizes = np.bincount(np.asarray(chart), minlength=len(self._euler))
        bad = np.nonzero(self._euler != 1)[0]
        if (sizes[bad] > self.TINY_CHART_FACES).any():
            return None
        return len(bad)

    def all_disks(self, seams):
        """True si todas las islas se pueden aplanar: discos, o discos con agujeros propios del modelo
        (ojos, boca) que ninguna costura toca. Euler V - E + F = 1 - agujeros. Devuelve (ok, nº de islas)."""
        mask = self.seam_mask(seams)
        key = mask.tobytes()
        found = self._disks_cache.get(key)
        if found is None:
            chart, count = self._charts(mask)
            euler = np.bincount(chart, minlength=count)  # caras
            # agujeros del modelo que ninguna costura toca
            seam_vertex = np.zeros(len(self.points), dtype=bool)
            seam_vertex[self.edge_ends[mask].ravel()] = True
            touched = np.zeros(len(self.loops), dtype=bool)
            touched[self.loop_index[seam_vertex[self.loop_vertices]]] = True
            euler = euler + np.bincount(chart[self.loop_face[~touched]], minlength=count)
            # aristas: una arista interior sin costura cuenta una vez; las demás, una por cada cara
            joined = np.zeros(self.edge_count, dtype=bool)
            joined[self.interior_edges] = ~mask[self.interior_edges]
            euler = euler - np.bincount(chart[self.interior_first[~mask[self.interior_edges]]], minlength=count)
            cut = ~joined[self.incident_edge]
            euler = euler - np.bincount(chart[self.incident_face[cut]], minlength=count)
            # vértices: cuántos "abanicos" de caras (unidos por aristas no cortadas) tiene cada vértice
            fan = _components(len(self.node_face), self.link_a[~mask[self.link_edge]],
                              self.link_b[~mask[self.link_edge]])
            roots = np.nonzero(fan == np.arange(len(fan)))[0]
            euler = euler + np.bincount(chart[self.node_face[roots]], minlength=count)
            found = (euler, count)
            if len(self._disks_cache) >= 32:
                self._disks_cache.clear()
            self._disks_cache[key] = found
        self._euler, count = found
        return int(np.count_nonzero(self._euler != 1)) <= self.tolerated, count

    def make_disks(self, seams):
        """Añade los cortes que faltan para que todas las islas se puedan aplanar.

        Unfold3D a veces deja una isla con forma de toro o de tubo abierto por un solo tajo (con un
        toro de prueba: 31-88% de caras estiradas más de 1,5x). Se usa el grafo de corte clásico:
        árbol de caras que cruza primero las aristas más visibles (así no se cortan) y, de las aristas
        que quedan fuera del árbol, se podan las ramas sueltas. Lo que sobrevive son los cortes
        imprescindibles, por las zonas menos visibles.
        """
        seams = set(seams) - self.border
        parent = list(range(self.face_count))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        candidates = set()
        self.cost  # noqa: B018 (calcula también _cost_list)
        cost = self._cost_list
        interior = [e for e, faces in enumerate(self.edge_f) if len(faces) == 2 and e not in seams]
        for e in sorted(interior, key=lambda e: -cost[e]):
            a, b = find(self.edge_f[e][0]), find(self.edge_f[e][1])
            if a != b:
                parent[a] = b
            else:
                candidates.add(e)
        # los agujeros propios del modelo que ninguna costura toca no anclan cortes
        seam_vertices = {v for e in seams for v in self.edge_v[e]}
        free_holes = set()
        for loop in self.loops:
            if not loop & seam_vertices:
                free_holes |= {e for v in loop for e in self.vertex_edges[v] if e in self.border}
        anchors = seams | (self.border - free_holes)
        # una pieza cerrada sin ningún corte (esfera) necesita al menos uno: la arista más escondida
        chart, count = self.charts(seams)
        anchored = {chart[f] for e in anchors for f in self.edge_f[e]}
        cheapest = {}
        for e in candidates:
            c = chart[self.edge_f[e][0]]
            if c not in anchored and (c not in cheapest or cost[e] < cost[cheapest[c]]):
                cheapest[c] = e
        forced = set(cheapest.values())
        # una sola arista no abre nada (sus dos extremos siguen siendo un punto UV cada uno): hacen falta dos seguidas
        for e in list(forced):
            around = [x for v in self.edge_v[e] for x in self.vertex_edges[v] if x != e and x in candidates]
            if not around:
                around = [x for v in self.edge_v[e] for x in self.vertex_edges[v] if x != e and x not in self.border]
            if around:
                forced.add(min(around, key=lambda x: cost[x]))
        candidates -= forced
        seams = seams | forced
        anchors |= forced
        degree = {}
        for e in candidates | anchors:
            for v in self.edge_v[e]:
                degree[v] = degree.get(v, 0) + 1
        stack = [v for v, d in degree.items() if d == 1]
        while stack:
            v = stack.pop()
            if degree.get(v) != 1:
                continue
            edge = next((e for e in self.vertex_edges[v] if e in candidates), None)
            if edge is None:
                continue
            candidates.discard(edge)
            for w in self.edge_v[edge]:
                degree[w] -= 1
                if degree[w] == 1:
                    stack.append(w)
        return seams | candidates

    # ---------------------------------------------------------------- tramos de costura

    def chains(self, seams):
        """Tramos de costura entre extremos (cruces, puntas o bordes): [(lista de aristas, v0, v1)]."""
        degree = {}
        for e in seams:
            for v in self.edge_v[e]:
                degree[v] = degree.get(v, 0) + 1
        ends = {v for v, d in degree.items() if d != 2 or v in self.border_vertices}
        if self.fixed:
            # un tramo es entero fijo o entero libre: donde una costura fija sigue en una libre empieza otro tramo
            kinds = {}
            for e in seams:
                for v in self.edge_v[e]:
                    kinds.setdefault(v, set()).add(e in self.fixed)
            ends |= {v for v, kind in kinds.items() if len(kind) == 2}
        seen, result = set(), []
        for start in ends:
            for e in self.vertex_edges[start]:
                if e not in seams or e in seen:
                    continue
                chain, v = [], start
                while True:
                    seen.add(e)
                    chain.append(e)
                    a, b = self.edge_v[e]
                    v = b if a == v else a
                    if v in ends:
                        break
                    nxt = [x for x in self.vertex_edges[v] if x in seams and x not in seen]
                    if not nxt:
                        break
                    e = nxt[0]
                result.append((chain, start, v))
        return result, degree

    def ring(self, vertices, steps):
        """Vértices a `steps` aristas o menos de `vertices`."""
        result = set(vertices)
        frontier = set(vertices)
        for _ in range(steps):
            nxt = set()
            for v in frontier:
                for e in self.vertex_edges[v]:
                    for w in self.edge_v[e]:
                        if w not in result:
                            nxt.add(w)
            result |= nxt
            frontier = nxt
        return result

    def border_loop(self, vertex):
        """Vértices del agujero (borde abierto) al que pertenece `vertex`."""
        loop, stack = {vertex}, [vertex]
        while stack:
            v = stack.pop()
            for e in self.vertex_edges[v]:
                if e in self.border:
                    for w in self.edge_v[e]:
                        if w not in loop:
                            loop.add(w)
                            stack.append(w)
        return loop

    # girar cuesta bastante: una escalera sale el triple de cara que seguir el loop
    TURN_PENALTY = 2.0

    def _sharing(self, edge):
        """Aristas que comparten cara con `edge` (para el castigo por girar)."""
        found = self._neighbors.get(edge)
        if found is None:
            if not hasattr(self, "_face_edges"):
                self._face_edges = [[] for _ in range(self.face_count)]
                for e, faces in enumerate(self.edge_f):
                    for f in faces:
                        self._face_edges[f].append(e)
            found = self._neighbors[edge] = frozenset(e for f in self.edge_f[edge] for e in self._face_edges[f])
        return found

    def _paths(self, start, blocked_vertices, blocked_edges, allowed=None, stop=None):
        """Dijkstra desde start (un vértice o un conjunto). Devuelve (distancia por vértice, rastro).

        Girar (pasar a una arista que comparte cara con la anterior) cuesta un extra: así la costura
        sigue los loops en línea recta en vez de hacer escalera en diagonal.

        allowed: lista de bool por arista; las que no lo están se tratan como bloqueadas.
        stop: vértices de destino. Si se da, se para al terminar la capa del primer destino que se alcanza:
        las distancias y el rastro de ese destino (y de los que empaten con él) son ya las definitivas, y los
        que llamaban solo miraban los destinos. Evita recorrer toda la isla para cada tramo.
        """
        starts = set(start) if isinstance(start, (set, frozenset, list, tuple)) else {start}
        self.cost  # noqa: B018 (calcula también _cost_list)
        cost = self._cost_list
        edge_v, vertex_edges = self.edge_v, self.vertex_edges
        turn = self.TURN_PENALTY
        inf = math.inf
        # estado = (vértice, arista por la que se llegó)
        best = {(v, -1): 0.0 for v in starts}
        prev = {}
        dist = {v: 0.0 for v in starts}
        arrival = {v: (v, -1) for v in starts}
        heap = [(0.0, v, -1) for v in starts]
        heapq.heapify(heap)
        pop, push = heapq.heappop, heapq.heappush
        limit = inf
        while heap:
            d, v, came = pop(heap)
            if d > limit:
                break
            if d > best.get((v, came), inf):
                continue
            if stop is not None and limit == inf and v in stop and v not in starts:
                limit = d
            if v in blocked_vertices and v not in starts:
                continue  # se puede llegar pero no pasar a través
            sharing = self._sharing(came) if came >= 0 else ()
            for e in vertex_edges[v]:
                if e in blocked_edges or e == came:
                    continue
                if allowed is not None and not allowed[e]:
                    continue
                a, b = edge_v[e]
                w = b if a == v else a
                step = cost[e]
                if e in sharing:
                    step += turn * step
                nd = d + step
                if nd < best.get((w, e), inf):
                    best[(w, e)] = nd
                    prev[(w, e)] = (v, came)
                    push(heap, (nd, w, e))
                    if nd < dist.get(w, inf):
                        dist[w] = nd
                        arrival[w] = (w, e)
        return dist, (prev, arrival)

    def _trace(self, trail, start, end):
        prev, arrival = trail
        path, state = [], arrival[end]
        while state[1] >= 0:
            path.append(state[1])
            state = prev[state]
        return path


def mirror_edges(graph, tolerance=1e-4):
    """Arista espejo (reflejo en X por el centro del modelo) de cada arista, o None si la malla no es
    simétrica. Exige que casi todos los vértices tengan pareja (las mallas del retopo simétrico la
    tienen exacta). Solo depende de la geometría: se calcula una vez por grafo."""
    if tolerance == 1e-4:
        if graph._mirror is None:
            graph._mirror = _mirror_edges(graph, tolerance)
        return graph._mirror
    return _mirror_edges(graph, tolerance)


def _mirror_edges(graph, tolerance):
    points = graph.points
    if not len(points):
        return None, None
    low, high = points.min(axis=0), points.max(axis=0)
    size = float(np.linalg.norm(high - low)) or 1.0
    center = 0.5 * (low[0] + high[0])
    step = tolerance * size
    keys = {}
    for i, p in enumerate(np.round(points / step).astype(np.int64)):
        keys.setdefault(tuple(p), i)
    mirrored = points.copy()
    mirrored[:, 0] = 2.0 * center - mirrored[:, 0]
    partner = np.full(len(points), -1, dtype=np.int64)
    offsets = [(dx, dy, dz) for dx in (-1, 0, 1) for dy in (-1, 0, 1) for dz in (-1, 0, 1)]
    for i, q in enumerate(np.round(mirrored / step).astype(np.int64)):
        for dx, dy, dz in offsets:
            j = keys.get((q[0] + dx, q[1] + dy, q[2] + dz))
            if j is not None and np.linalg.norm(points[j] - mirrored[i]) <= 2 * step:
                partner[i] = j
                break
    if np.mean(partner >= 0) < MIRROR_MIN_MATCH:
        return None, center
    by_vertices = {frozenset(v): e for e, v in enumerate(graph.edge_v)}
    edge_mirror = []
    for a, b in graph.edge_v:
        if partner[a] < 0 or partner[b] < 0:
            edge_mirror.append(None)
        else:
            edge_mirror.append(by_vertices.get(frozenset((int(partner[a]), int(partner[b])))))
    if np.mean([m is not None for m in edge_mirror]) < MIRROR_MIN_MATCH:
        return None, center
    return edge_mirror, center


# fracción de vértices y aristas que deben tener pareja para considerar la malla simétrica
MIRROR_MIN_MATCH = 0.98


def symmetrize_seams(transform, seams, graph=None):
    """Costuras simétricas: las del lado +X (y las del centro) se copian al lado -X.

    Así cada isla tiene una gemela con la misma forma (el brazo izquierdo y el derecho), que es lo
    que se espera al texturizar un personaje. Devuelve las costuras nuevas o None si la malla no es
    simétrica o el resultado no se puede aplanar.
    """
    graph = graph or SeamGraph(transform)
    mirror, center = mirror_edges(graph)
    if mirror is None:
        return None
    seams = set(seams) - graph.border
    for _ in range(3):
        result = set()
        for e in seams:
            a, b = graph.edge_v[e]
            mid = 0.5 * (graph.points[a][0] + graph.points[b][0])
            if mid >= center - 1e-6:
                result.add(e)
                if mirror[e] is not None:
                    result.add(mirror[e])
        result = (result | graph.fixed) - graph.border
        if graph.all_disks(result)[0]:
            return sorted(result)
        # algún corte del lado -X era imprescindible: se completan los que faltan y se repite
        seams = graph.make_disks(result)
    return None


def fix_charts(transform, seams, graph=None):
    """Si alguna isla no se puede aplanar, devuelve (costuras con los cortes que faltan, nº de cortes
    añadidos); si todas están bien, None."""
    graph = graph or SeamGraph(transform)
    seams = set(seams) - graph.border
    if graph.all_disks(seams)[0]:
        return None
    fixed = graph.make_disks(seams)
    if fixed == seams:
        return None
    return sorted(fixed), len(fixed - seams)


# Divisor de islas propio. u3dAutoSeam con splitShells > 0 rompe Maya por dentro con mallas densas (violación de acceso
# con 60.000 caras; no se puede capturar desde Python), a veces da error con 20.000 (E62044) y corta en zigzag.
# Cuánto cuesta entrar en una región una cara cuya normal se aparta de la media de la región (idea de D-Charts,
# Julius, Kraevoy y Sheffer 2005): así las regiones son casi planas y sus fronteras caen donde la superficie gira.
CHART_FLATNESS = 3.0
CHART_ROUNDS = 4
# las regiones salen desiguales: se pide un poco más de la cuenta para que pocas se pasen del tamaño máximo
CHART_TARGET = 0.7
CHART_MIN_FACES = 32


def hard_surface_seams(transform, graph, angle):
    """Costuras de un modelo hard surface: los cantos vivos que rodean una zona entera. Un canto que se queda a medias no
    separa nada y no se corta."""
    from .uv import _long_chains, hard_angle_edges
    seams = set(_long_chains(transform, hard_angle_edges(transform, angle))) - graph.border
    chart, _ = graph.charts(seams)
    return {e for e in seams if chart[graph.edge_f[e][0]] != chart[graph.edge_f[e][1]]}


def _flat_charts(graph, chart, count):
    """(qué islas son planas, normal media de cada una)."""
    mean = np.column_stack([np.bincount(chart, weights=graph.face_normal[:, k] * graph.face_area, minlength=count)
                            for k in range(3)])
    mean /= np.maximum(np.linalg.norm(mean, axis=1, keepdims=True), 1e-30)
    worst = np.ones(count)
    np.minimum.at(worst, chart, np.einsum("ij,ij->i", graph.face_normal, mean[chart]))
    return worst >= FLAT_CHART, mean


# una isla desenrollada cara a cara vale si sus aristas conservan su longitud (error medio): planos, tubos y conos
UNROLL_MAX_ERROR = 0.03


def unroll_charts(graph, seams):
    """Desenrolla cada isla cara a cara, como un recortable. En un plano, un tubo o un cono es exacto; donde la superficie
    tiene curvatura de verdad las caras no casan. Devuelve (UV de cada esquina de cara, qué islas han casado)."""
    mask = graph.seam_mask(seams)
    chart, count = graph.charts(seams)
    corners = graph.points[graph.corner_vertex]
    face_of = np.repeat(np.arange(graph.face_count), graph.corner_count)
    first = np.cumsum(graph.corner_count) - graph.corner_count
    # cada cara tumbada en su propio plano, en números complejos: girarla es multiplicar
    side = corners[first + 1] - corners[first]
    side -= np.einsum("ij,ij->i", side, graph.face_normal)[:, None] * graph.face_normal
    side /= np.maximum(np.linalg.norm(side, axis=1, keepdims=True), 1e-30)
    up = np.cross(graph.face_normal, side)
    local = corners - graph.face_center[face_of]
    flat = np.einsum("ij,ij->i", local, side[face_of]) + 1j * np.einsum("ij,ij->i", local, up[face_of])
    where = [dict(zip(graph.corner_vertex[s:s + n].tolist(), flat[s:s + n].tolist()))
             for s, n in zip(first.tolist(), graph.corner_count.tolist())]
    neighbours = [[] for _ in range(graph.face_count)]
    free = ~mask[graph.interior_edges]
    for e, f, g in zip(graph.interior_edges[free].tolist(), graph.interior_first[free].tolist(),
                       graph.interior_second[free].tolist()):
        neighbours[f].append((e, g))
        neighbours[g].append((e, f))
    turn = np.ones(graph.face_count, dtype=complex)
    move = np.zeros(graph.face_count, dtype=complex)
    middle = np.column_stack([np.bincount(chart, weights=graph.face_center[:, k], minlength=count) for k in range(3)])
    middle /= np.maximum(np.bincount(chart, minlength=count), 1)[:, None]
    far = np.linalg.norm(graph.face_center - middle[chart], axis=1)
    order = np.lexsort((far, chart))
    starts = order[np.unique(chart[order], return_index=True)[1]].tolist()     # la cara más céntrica de cada isla
    seen = set(starts)
    queue = collections.deque(starts)
    while queue:
        f = queue.popleft()
        for e, g in neighbours[f]:
            if g in seen:
                continue
            seen.add(g)
            a, b = graph.edge_v[e]
            pa, pb = where[f][a] * turn[f] + move[f], where[f][b] * turn[f] + move[f]
            step = (pb - pa) / ((where[g][b] - where[g][a]) or 1.0)
            turn[g] = step / (abs(step) or 1.0)
            move[g] = 0.5 * (pa + pb) - 0.5 * (where[g][a] + where[g][b]) * turn[g]
            queue.append(g)
    placed = flat * turn[face_of] + move[face_of]
    # las esquinas que comparten punto UV se promedian; si la isla casa ya coincidían
    keep = ~mask[graph.link_edge]
    fan = _components(len(graph.node_face), graph.link_a[keep], graph.link_b[keep])[graph.corner_node]
    total = np.maximum(np.bincount(fan), 1)
    placed = (np.bincount(fan, weights=placed.real) / total + 1j * (np.bincount(fan, weights=placed.imag) / total))[fan]
    following = np.arange(len(placed)) + 1
    following[first + graph.corner_count - 1] = first
    length = np.linalg.norm(corners[following] - corners, axis=1)
    error = np.bincount(chart[face_of], weights=np.abs(np.abs(placed[following] - placed) - length), minlength=count)
    fits = error <= UNROLL_MAX_ERROR * np.bincount(chart[face_of], weights=length, minlength=count)
    return np.column_stack([placed.real, placed.imag]), fits


def open_flat_rings(graph, seams):
    """Quita los cortes que solo abren un anillo plano (una tapa con agujero): se despliega entero tal cual."""
    chart, count = graph.charts(seams)
    flat, _ = _flat_charts(graph, chart, count)
    return {e for e in seams if e in graph.fixed or chart[graph.edge_f[e][0]] != chart[graph.edge_f[e][1]]
            or not flat[chart[graph.edge_f[e][0]]]}


def _grow_regions(neighbors, normals, seeds, proxies):
    """Crece las regiones a la vez desde sus semillas por el camino más barato entre caras. proxies: normal media de cada
    región, o None para distancia pura. Devuelve (región de cada cara, distancia a su semilla)."""
    count = len(neighbors)
    region = [-1] * count
    dist = [math.inf] * count
    heap = []
    for k, seed in enumerate(seeds):
        dist[seed] = 0.0
        heap.append((0.0, seed, k))
    heapq.heapify(heap)
    pop, push = heapq.heappop, heapq.heappush
    done = [False] * count
    while heap:
        d, f, k = pop(heap)
        if done[f]:
            continue
        done[f] = True
        region[f] = k
        for g, step in neighbors[f]:
            if done[g]:
                continue
            if proxies is not None:
                n, m = normals[g], proxies[k]
                step *= 1.0 + CHART_FLATNESS * (1.0 - (n[0] * m[0] + n[1] * m[1] + n[2] * m[2]))
            nd = d + step
            if nd < dist[g]:
                dist[g] = nd
                push(heap, (nd, g, k))
    return np.array(region, dtype=np.int64), np.array(dist)


def flat_regions(graph, faces, count, mask):
    """Parte las caras `faces` (una isla, sin cruzar las costuras de `mask`) en `count` regiones compactas y casi planas.
    Semillas por el punto más lejano (acaban en las puntas: manos, pies, cabeza) y unas vueltas de Lloyd. Devuelve
    (aristas de frontera entre regiones, región de cada cara de `faces`)."""
    index = np.full(graph.face_count, -1, dtype=np.int64)
    index[faces] = np.arange(len(faces))
    a, b = index[graph.interior_first], index[graph.interior_second]
    keep = (a >= 0) & (b >= 0) & ~mask[graph.interior_edges]
    a, b, edges = a[keep], b[keep], graph.interior_edges[keep]
    centers = graph.face_center[faces]
    steps = np.linalg.norm(centers[a] - centers[b], axis=1)
    neighbors = [[] for _ in range(len(faces))]
    for x, y, step in zip(a.tolist(), b.tolist(), steps.tolist()):
        neighbors[x].append((y, step))
        neighbors[y].append((x, step))
    normals = graph.face_normal[faces]
    normal_list = normals.tolist()
    area = graph.face_area[faces]
    # semillas: la cara más lejana de todas las anteriores
    _, dist = _grow_regions(neighbors, normal_list, [0], None)
    seeds = [int(np.argmax(np.where(np.isfinite(dist), dist, -1.0)))]
    for _ in range(count - 1):
        _, dist = _grow_regions(neighbors, normal_list, seeds, None)
        seeds.append(int(np.argmax(np.where(np.isfinite(dist), dist, -1.0))))
    proxies = None
    region = None
    for _ in range(CHART_ROUNDS):
        region, _ = _grow_regions(neighbors, normal_list, seeds, proxies)
        proxies, seeds = [], []
        for k in range(count):
            members = np.nonzero(region == k)[0]
            mean = (normals[members] * area[members, None]).sum(axis=0)
            proxies.append((mean / max(float(np.linalg.norm(mean)), 1e-12)).tolist())
            # nueva semilla: la cara más cercana al centro de la región
            middle = (centers[members] * area[members, None]).sum(axis=0) / max(float(area[members].sum()), 1e-30)
            seeds.append(int(members[np.argmin(((centers[members] - middle) ** 2).sum(axis=1))]))
    region, _ = _grow_regions(neighbors, normal_list, seeds, proxies)
    return edges[region[a] != region[b]].tolist(), region


# coseno mínimo entre cada cara y la dirección media de su isla para darla por plana
FLAT_CHART = 0.999


def split_big_charts(graph, seams, max_fraction, keep_unrollable=False):
    """Parte las islas con más de `max_fraction` del área en regiones casi planas. Devuelve (costuras, islas partidas).
    keep_unrollable: un plano o un tubo no se parten, por grandes que sean."""
    seams = set(seams) - graph.border
    total = float(graph.face_area.sum()) or 1.0
    split = 0
    for _ in range(3):
        chart, charts = graph.charts(seams)
        area = np.bincount(chart, weights=graph.face_area, minlength=charts)
        sizes = np.bincount(chart, minlength=charts)
        big = np.nonzero((area > max_fraction * total) & (sizes >= CHART_MIN_FACES))[0]
        if not len(big):
            break
        mask = graph.seam_mask(seams)
        added = set()
        if keep_unrollable:
            big = big[~unroll_charts(graph, seams)[1][big]]
        for c in big.tolist():
            normals = graph.face_normal[chart == c]
            middle = normals.mean(axis=0)
            if (normals @ middle).min() > FLAT_CHART * np.linalg.norm(middle):
                continue        # ya es plana: partirla solo añade costuras y desaprovecha textura
            count = max(2, int(math.ceil(area[c] / (max_fraction * CHART_TARGET * total))))
            count = min(count, int(sizes[c] // CHART_MIN_FACES))
            if count < 2:
                continue
            edges, _ = flat_regions(graph, np.nonzero(chart == c)[0], count, mask)
            added.update(edges)
            split += 1
        if not added:
            break
        seams |= added
        if not graph.all_disks(seams)[0]:
            seams = graph.make_disks(seams)
    return seams, split


# una isla se vuelve a partir si más de esta fracción de sus caras estira más de 1,5x
REFINE_BAD_SHARE = 0.20


def split_stretched_charts(graph, seams, stretch):
    """Parte en zonas casi planas las islas que siguen estirando tras desplegarlas: una superficie muy curva (alas, pelo,
    un animal) no se aplana sin más cortes, y son las cifras las que dicen dónde hacen falta. Devuelve (costuras, partidas)."""
    seams = set(seams) - graph.border
    chart, charts = graph.charts(seams)
    sizes = np.bincount(chart, minlength=charts)
    bad = np.bincount(chart, weights=(np.asarray(stretch) > 1.5).astype(float), minlength=charts) / np.maximum(sizes, 1)
    mask = graph.seam_mask(seams)
    added = set()
    split = 0
    for c in np.nonzero((bad > REFINE_BAD_SHARE) & (sizes >= 2 * CHART_MIN_FACES))[0].tolist():
        count = min(2 + int(bad[c] > 0.3), int(sizes[c] // CHART_MIN_FACES))
        edges, _ = flat_regions(graph, np.nonzero(chart == c)[0], count, mask)
        if edges:
            added.update(edges)
            split += 1
    if added:
        seams |= added
        if not graph.all_disks(seams)[0]:
            seams = graph.make_disks(seams)
    return seams, split


def split_charts_in_two(graph, seams, bad_faces):
    """Parte en dos cada isla (con caras de sobra) que tiene caras de `bad_faces`. Devuelve (costuras, caras de esas islas);
    sin caras si ninguna se puede partir."""
    seams = set(seams) - graph.border
    chart, count = graph.charts(seams)
    sizes = np.bincount(chart, minlength=count)
    mask = graph.seam_mask(seams)
    added = set()
    touched = []
    for c in np.unique(chart[np.asarray(bad_faces, dtype=np.int64)]).tolist():
        if sizes[c] < 2 * CHART_MIN_FACES:
            continue
        faces = np.nonzero(chart == c)[0]
        edges, _ = flat_regions(graph, faces, 2, mask)
        if edges:
            added.update(edges)
            touched.append(faces)
    if not added:
        return seams, []
    wanted = seams | added
    if not graph.all_disks(wanted)[0]:
        tolerated = graph.tolerated
        graph.all_disks(seams)
        graph.tolerated = int(np.count_nonzero(graph._euler != 1))
        if not graph.all_disks(wanted)[0]:
            wanted = graph.make_disks(wanted)
        graph.tolerated = tolerated
    return wanted, np.concatenate(touched).tolist()


# un corte en punta más corto que esta fracción de la diagonal no compensa: es un micro corte
SHORT_SLIT = 0.03
SMALL_MERGE_ROUNDS = 200


def clean_small_cuts(graph, seams, merge_area):
    """Quita los micro cortes: cortes en punta muy cortos (no separan nada) e islas diminutas cosidas a la vecina con la que
    más borde comparten. Si alguna isla de la malla ya no era un disco, eso no impide coser las demás: basta con que no
    aparezca ninguna nueva. Devuelve (costuras, cortes quitados, islas cosidas)."""
    seams = (set(seams) | graph.fixed) - graph.border
    tolerated = graph.tolerated
    graph.all_disks(seams)
    graph.tolerated = int(np.count_nonzero(graph._euler != 1))
    try:
        size = float(np.linalg.norm(graph.points.max(axis=0) - graph.points.min(axis=0))) or 1.0
        slits = merged = 0
        chains, degree = graph.chains(seams)
        for chain, a, b in chains:
            tip = (degree.get(a, 0) == 1 and a not in graph.border_vertices) or (
                degree.get(b, 0) == 1 and b not in graph.border_vertices)
            if not tip or graph.fixed.intersection(chain) or sum(graph.length[e] for e in chain) >= SHORT_SLIT * size:
                continue
            trial = seams - set(chain)
            if graph.all_disks(trial)[0]:
                seams = trial
                slits += 1
        total = float(graph.face_area.sum())
        refused = set()
        for _ in range(SMALL_MERGE_ROUNDS):
            chart, count = graph.charts(seams)
            area = np.bincount(chart, weights=graph.face_area, minlength=count)
            sides = {}
            for e in seams:
                faces = graph.edge_f[e]
                if len(faces) == 2 and chart[faces[0]] != chart[faces[1]]:
                    for mine, other in ((faces[0], faces[1]), (faces[1], faces[0])):
                        if area[chart[mine]] < merge_area * total:
                            sides.setdefault(int(chart[mine]), {}).setdefault(int(chart[other]), []).append(e)
            done = False
            for c in sorted(sides, key=lambda c: area[c]):
                key = frozenset(np.nonzero(chart == c)[0][:8].tolist())
                if key in refused:
                    continue
                for other, edges in sorted(sides[c].items(), key=lambda item: -len(item[1])):
                    if graph.fixed.intersection(edges):
                        continue
                    trial = seams - set(edges)
                    if graph.all_disks(trial)[0]:
                        seams = trial
                        merged += 1
                        done = True
                        break
                if done:
                    break
                refused.add(key)
            if not done:
                break
        return seams, slits, merged
    finally:
        graph.tolerated = tolerated


def _chain_cost(graph, chain):
    return sum(graph.cost[e] for e in chain) + sum(
        graph.TURN_PENALTY * graph.cost[e2] for e1, e2 in zip(chain, chain[1:])
        if set(graph.edge_f[e1]).intersection(graph.edge_f[e2]))


def reroute_slits(graph, seams):
    """Vuelve a trazar los cortes que abren un tubo por el sitio menos visible.

    Un tubo (torso, brazo, pierna) necesita un corte a lo largo para desplegarse. Unfold3D lo pone
    donde le viene bien (en el humano, por delante del pecho). Ese corte es un tramo con la misma isla
    a los dos lados que une dos bordes distintos de la isla (cuello y cintura). Aquí se busca el camino
    más barato entre esos dos bordes, con los extremos libres de deslizarse por ellos: así acaba en la
    espalda o bajo los brazos. Devuelve (costuras, nº de cortes movidos).
    """
    moved = 0
    for _ in range(20):
        changed = False
        chains, _ = graph.chains(seams)
        # las costuras no cambian dentro de esta vuelta (se sale al primer cambio): las islas se miden una vez
        chart, count = graph.charts(seams)
        for chain, a, b in chains:
            faces = graph.edge_f[chain[0]]
            if len(faces) != 2 or not set(chain) <= seams or graph.fixed.intersection(chain):
                continue
            if chart[faces[0]] != chart[faces[1]]:
                continue  # separa dos islas: no es un corte de tubo
            c = chart[faces[0]]
            others = seams - set(chain)
            inside = chart == c
            # bordes de la isla sin este corte: aristas de costura o de borde que tocan sus caras
            touching = np.bincount(graph.incident_edge[inside[graph.incident_face]], minlength=graph.edge_count) > 0
            candidates = np.fromiter(others | graph.border, dtype=np.int64, count=len(others | graph.border))
            rim = candidates[touching[candidates]].tolist()
            # componentes conexas de esos bordes
            parent = {}

            def find(x):
                while parent.setdefault(x, x) != x:
                    x = parent[x]
                return x
            for e in rim:
                u, v = graph.edge_v[e]
                parent[find(u)] = find(v)
            if a not in parent or b not in parent or find(a) == find(b):
                continue
            sources = {v for v in parent if find(v) == find(a)}
            targets = {v for v in parent if find(v) == find(b)}
            # aristas por las que se puede pasar: interiores, sin costura y con las dos caras dentro de la isla
            allowed = np.zeros(graph.edge_count, dtype=bool)
            inner = graph.interior_edges
            allowed[inner] = (~graph.seam_mask(others)[inner]) & inside[graph.interior_first] & inside[graph.interior_second]
            blocked_vertices = set(parent) - sources - targets
            # tampoco a lo largo de un borde (dejaría tiras): los vértices del borde de origen solo
            # sirven para salir
            dist, trail = graph._paths(sources, blocked_vertices | targets, (), allowed.tolist(), targets)
            reachable = [v for v in targets if v in dist]
            if not reachable:
                continue
            end = min(reachable, key=dist.get)
            if dist[end] >= SLIT_GAIN * _chain_cost(graph, chain):
                continue
            path = graph._trace(trail, None, end)
            trial = others | set(path)
            ok, new_count = graph.all_disks(trial)
            if ok and new_count == count:
                seams = trial
                moved += 1
                changed = True
                break
        if not changed:
            break
    return seams, moved


# un tramo se vuelve a trazar si el camino nuevo cuesta menos de esta fracción del actual
RELOCATE_GAIN = 0.95
# un corte de tubo solo se mueve si el camino nuevo cuesta menos de esta fracción del actual
SLIT_GAIN = 0.85
# exposición (coste / longitud) a partir de la cual una costura central se considera visible
CENTER_EXPOSURE = 0.3


def optimize_seams(transform, seams, merge_area=0.005, passes=3, relocate=True, remove_exposed=True,
                   merge_tiny=True, reroute=True, graph=None):
    """Devuelve (costuras nuevas, informe). `seams`: índices de arista con costura (sin bordes).

    remove_exposed: True quita todos los tramos visibles que sobran; "light" solo los que unen un
    agujero (ojo, boca) con el resto y el corte central de delante que parte en dos mitades una isla
    que ya está cortada por detrás (el torso); False no quita ninguno.
    graph: si se da, se reutiliza (la tolerancia de islas diminutas se devuelve como estaba al terminar).
    """
    graph = graph or SeamGraph(transform)
    tolerated = graph.tolerated
    try:
        return _optimize_seams(graph, seams, merge_area, passes, relocate, remove_exposed, merge_tiny, reroute)
    finally:
        graph.tolerated = tolerated


def _optimize_seams(graph, seams, merge_area, passes, relocate, remove_exposed, merge_tiny, reroute):
    seams = (set(seams) | graph.fixed) - graph.border
    report = {"moved": 0, "merged": 0, "rerouted": 0, "cost_before": float(sum(graph.cost[e] for e in seams))}
    ok, report["charts_before"] = graph.all_disks(seams)
    tiny = graph.tiny_non_disks(seams)
    if not ok and tiny is not None:
        # restos diminutos que no son disco (en el humano, 2 islas de 2 caras alrededor de un agujero
        # de 4 aristas): se toleran tal cual y se optimiza el resto, sin crear islas malas nuevas
        graph.tolerated = tiny
        ok = True
    if not ok:
        # Unfold3D dejó alguna isla que no es disco (fix_charts lo arregla antes): no se toca nada
        report["charts_after"] = report["charts_before"]
        report["cost_after"] = report["cost_before"]
        return sorted(seams), report

    if reroute:
        seams, report["rerouted"] = reroute_slits(graph, seams)

    for _ in range(passes if relocate else 0):
        changed = False
        chains, degree = graph.chains(seams)
        for chain, a, b in chains:
            if not set(chain) <= seams or graph.fixed.intersection(chain):
                continue  # este tramo ya cambió en esta pasada, o es un borde de material
            others = seams - set(chain)
            blocked_vertices = {v for e in others for v in graph.edge_v[e]} | graph.border_vertices
            old_cost = sum(graph.cost[e] for e in chain) + sum(
                graph.TURN_PENALTY * graph.cost[e2] for e1, e2 in zip(chain, chain[1:])
                if set(graph.edge_f[e1]).intersection(graph.edge_f[e2]))
            dead_end = degree.get(b, 0) == 1 and b not in graph.border_vertices
            if b in graph.border_vertices and a not in graph.border_vertices:
                a, b = b, a
            if a in graph.border_vertices:
                # tramo que une un agujero (ojo, boca) con el resto: puede salir de cualquier punto
                # del agujero y llegar a cualquier otra costura o agujero por el camino más escondido
                loop = graph.border_loop(a)
                targets = (blocked_vertices - loop) | {v for e in others for v in graph.edge_v[e]}
                dist, prev = graph._paths(loop, (blocked_vertices | targets) - loop, others, stop=targets)
                reachable = [v for v in targets if v in dist and v not in loop]
                if not reachable:
                    continue
                end = min(reachable, key=dist.get)
                if dist[end] >= RELOCATE_GAIN * old_cost:
                    continue
                path = graph._trace(prev, None, end)
                trial = others | set(path)
                ok, count = graph.all_disks(trial)
                if ok and count == graph.charts(seams)[1]:
                    seams = trial
                    report["moved"] += 1
                    changed = True
                continue
            if dead_end:
                # corte de alivio en punta: Unfold3D lo puso ahí para no estirar; moverlo dejaba
                # islas en forma de tira
                continue
            # tampoco se puede ir pegado a otra costura (dejaría una tira de una cara de ancho),
            # salvo cerca de los extremos, donde hay que llegar a ellas
            near_ends = graph.ring({a, b}, 2)
            beside = graph.ring({v for e in others for v in graph.edge_v[e]}, 1) - near_ends
            dist, prev = graph._paths(a, (blocked_vertices | beside) - {a, b}, others, stop={b})
            end = b
            if end not in dist:
                continue
            if dist[end] >= RELOCATE_GAIN * old_cost:
                continue
            path = graph._trace(prev, a, end)
            trial = others | set(path)
            ok, count = graph.all_disks(trial)
            if ok and count == graph.charts(seams)[1]:
                seams = trial
                report["moved"] += 1
                changed = True
        if not changed:
            break

    # quitar tramos visibles que sobran:
    #  - los que unen un agujero (ojo, boca) con el resto: la isla puede tener agujeros
    #  - los que separan dos islas pequeñas que ya se tocan por otro tramo (la cabeza partida en
    #    mitades izquierda y derecha, con un corte por la cara y otro por la nuca)
    total_area = float(graph.face_area.sum())
    light = remove_exposed == "light"
    low, high = graph.points.min(axis=0), graph.points.max(axis=0)
    center_x = 0.5 * (low[0] + high[0])
    center_tolerance = 1e-4 * (float(np.linalg.norm(high - low)) or 1.0)

    def on_center(chain):
        return all(abs(graph.points[v][0] - center_x) <= center_tolerance
                   for e in chain for v in graph.edge_v[e])

    def exposure(chain):
        return sum(graph.cost[e] for e in chain) / max(sum(graph.length[e] for e in chain), 1e-9)

    if light:
        # costura central visible (por delante del pecho o de la cara): se quita y se dejan añadir los
        # cortes imprescindibles por lo menos visible (espalda, axilas)
        chains, _ = graph.chains(seams)
        drop = set()
        for chain, a, b in chains:
            if on_center(chain) and exposure(chain) >= CENTER_EXPOSURE and not graph.fixed.intersection(chain):
                drop |= set(chain)
        if drop:
            trial = graph.make_disks(seams - drop)
            ok, _ = graph.all_disks(trial)
            if ok and sum(graph.cost[e] for e in trial) < sum(graph.cost[e] for e in seams):
                seams = trial
                report["merged"] += 1

    for _ in range(100 if remove_exposed else 0):
        chart, count = graph.charts(seams)
        area = np.zeros(count)
        np.add.at(area, chart, graph.face_area)
        chains, degree = graph.chains(seams)
        pair_count = {}
        for chain, a, b in chains:
            faces = graph.edge_f[chain[0]]
            if len(faces) == 2 and chart[faces[0]] != chart[faces[1]]:
                pair = tuple(sorted((chart[faces[0]], chart[faces[1]])))
                pair_count[pair] = pair_count.get(pair, 0) + 1
        removed = False
        for chain, a, b in sorted(chains, key=lambda c: -exposure(c[0])):
            if exposure(chain) < 0.3:
                break
            if graph.fixed.intersection(chain):
                continue
            ends_on_hole = a in graph.border_vertices or b in graph.border_vertices
            if not ends_on_hole and (degree.get(a, 0) == 1 or degree.get(b, 0) == 1):
                continue  # corte de alivio en punta: hace falta para desplegar sin estirar
            faces = graph.edge_f[chain[0]]
            if len(faces) == 2 and chart[faces[0]] != chart[faces[1]]:
                pair = tuple(sorted((chart[faces[0]], chart[faces[1]])))
                if pair_count[pair] < 2:
                    continue
                if light:
                    # solo el corte central de delante entre dos mitades gemelas (torso, cabeza)
                    if not on_center(chain):
                        continue
                elif area[pair[0]] + area[pair[1]] > 0.12 * total_area:
                    continue
            elif not ends_on_hole:
                continue
            trial = seams - set(chain)
            if graph.all_disks(trial)[0]:
                seams = trial
                report["merged"] += 1
                removed = True
                break
        if not removed:
            break

    # islas diminutas: se cosen a la vecina con la que comparten más borde
    for _ in range(50 if merge_tiny else 0):
        chart, count = graph.charts(seams)
        area = np.zeros(count)
        np.add.at(area, chart, graph.face_area)
        merged = False
        for c in np.argsort(area):
            if area[c] >= merge_area * total_area:
                break
            shared = {}
            for e in seams:
                f = graph.edge_f[e]
                if len(f) == 2 and (chart[f[0]] == c) != (chart[f[1]] == c):
                    other = chart[f[1]] if chart[f[0]] == c else chart[f[0]]
                    shared.setdefault(other, []).append(e)
            for other, edges in sorted(shared.items(), key=lambda item: -len(item[1])):
                if graph.fixed.intersection(edges):
                    continue  # otro material: la isla se queda aparte
                trial = seams - set(edges)
                if graph.all_disks(trial)[0]:
                    seams = trial
                    report["merged"] += 1
                    merged = True
                    break
            if merged:
                break
        if not merged:
            break

    report["charts_after"] = graph.charts(seams)[1]
    report["cost_after"] = float(sum(graph.cost[e] for e in seams))
    return sorted(seams), report


# ---------------------------------------------------------------- costuras por loops (mallas de quads limpias)
#
# En una malla de quads hecha por parches (el motor nativo), las líneas rectas que salen de cada polo son los loops que
# la estructuran. Si las costuras solo pueden ir por ellas, los bordes de las islas son rectos y las islas salen como
# rectángulos de rejilla, como en un mapa hecho a mano. Las líneas parten la malla en celdas; las celdas se juntan,
# empezando por las que comparten más borde, mientras la isla siga siendo un disco y su curvatura total (lo que
# obliga a estirar al aplanar) no pase del límite. Un tubo tiene curvatura cero: se queda en una pieza con un solo
# corte a lo largo, que es lo que impide cerrarlo en anillo.

LOOP_CURVATURE_LIMIT = 1.6      # radianes de curvatura total (suma de |defecto angular|) por isla
LOOP_SMALL_FRACTION = 0.004     # islas con menos área que esto se juntan con su vecina aunque pasen del límite
LOOP_MIN_QUADS = 0.9            # fracción de quads para usar este método
LOOP_THIN = 0.012               # área / perímetro²: por debajo, una tira (1 x 20 quads o más) que se junta siempre


def _loop_lines(graph):
    """Aristas de las líneas rectas que salen de los polos (y de las esquinas del borde) hasta otro polo o un borde."""
    valence = np.array([len(edges) for edges in graph.vertex_edges])
    border_vertex = np.zeros(len(graph.points), dtype=bool)
    if graph.border_vertices:
        border_vertex[list(graph.border_vertices)] = True
    node = (~border_vertex & (valence != 4)) | (border_vertex & (valence != 3))
    faces_of = [set(f) for f in graph.edge_f]
    line = np.zeros(graph.edge_count, dtype=bool)
    for v in np.nonzero(node)[0]:
        for e in graph.vertex_edges[v]:
            if e in graph.border or line[e]:
                continue
            at, edge = int(v), e
            for _ in range(graph.edge_count):
                line[edge] = True
                a, b = graph.edge_v[edge]
                at = b if a == at else a
                if node[at] or border_vertex[at] or valence[at] != 4:
                    break
                follow = [c for c in graph.vertex_edges[at] if c != edge and not (faces_of[c] & faces_of[edge])]
                if len(follow) != 1 or line[follow[0]]:
                    break
                edge = follow[0]
    return line


def _face_curvature(graph):
    """|defecto angular| de cada vértice interior repartido entre sus caras: sumado por isla, su curvatura total."""
    counts, connects = graph.fn.getVertices()
    counts = np.array(counts, dtype=np.int64)
    flat = np.array(connects, dtype=np.int64)
    face_id = np.repeat(np.arange(len(counts)), counts)
    starts = np.repeat(np.cumsum(counts) - counts, counts)
    local = np.arange(len(flat)) - starts
    prev = flat[starts + (local - 1) % counts[face_id]]
    nxt = flat[starts + (local + 1) % counts[face_id]]
    u = graph.points[prev] - graph.points[flat]
    w = graph.points[nxt] - graph.points[flat]
    angle = np.arctan2(np.linalg.norm(np.cross(u, w), axis=1), np.einsum("ij,ij->i", u, w))
    total = np.bincount(flat, weights=angle, minlength=len(graph.points))
    share = np.bincount(flat, minlength=len(graph.points)).astype(float)
    defect = np.abs(2.0 * math.pi - total)
    if graph.border_vertices:
        defect[list(graph.border_vertices)] = 0.0
    return np.bincount(face_id, weights=defect[flat] / np.maximum(share[flat], 1.0), minlength=len(counts))


def loop_seams(graph, curvature_limit=LOOP_CURVATURE_LIMIT, small_fraction=LOOP_SMALL_FRACTION):
    """Costuras solo por loops, o None si la malla no es de quads. Devuelve (costuras, nº de islas)."""
    if np.mean(graph.corner_count == 4) < LOOP_MIN_QUADS:
        return None
    line = _loop_lines(graph)
    cell, count = graph._charts(line)
    area = np.bincount(cell, weights=graph.face_area, minlength=count)
    curvature = np.bincount(cell, weights=_face_curvature(graph), minlength=count)
    total_area = float(area.sum()) or 1.0
    # bordes compartidos entre celdas: aristas de línea interiores con una celda a cada lado
    shared = {}
    for e in np.nonzero(line)[0]:
        faces = graph.edge_f[e]
        if len(faces) != 2:
            continue
        a, b = int(cell[faces[0]]), int(cell[faces[1]])
        if a != b:
            shared.setdefault((min(a, b), max(a, b)), []).append(int(e))
    neighbours = [set() for _ in range(count)]
    perimeter = np.zeros(count)
    for (a, b), edges in shared.items():
        neighbours[a].add(b)
        neighbours[b].add(a)
        perimeter[a] += float(graph.length[edges].sum())
        perimeter[b] += float(graph.length[edges].sum())
    for e in graph.border:
        perimeter[cell[graph.edge_f[e][0]]] += graph.length[e]
    parent = list(range(count))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def one_arc(edges):
        """Las aristas forman un único camino abierto: juntar dos discos por ahí deja un disco."""
        degree = {}
        for e in edges:
            for v in graph.edge_v[e]:
                degree[v] = degree.get(v, 0) + 1
        if any(d > 2 for d in degree.values()):
            return False
        ends = sum(1 for d in degree.values() if d == 1)
        if ends != 2:
            return False
        # conexo: V - E = 1 en un camino
        return len(degree) - len(edges) == 1

    def merge(a, b):
        key = (min(a, b), max(a, b))
        edges = shared.pop(key)
        parent[b] = a
        area[a] += area[b]
        curvature[a] += curvature[b]
        perimeter[a] += perimeter[b] - 2.0 * float(graph.length[edges].sum())
        neighbours[a].discard(b)
        for c in neighbours[b]:
            if c == a:
                continue
            moved = shared.pop((min(b, c), max(b, c)))
            shared.setdefault((min(a, c), max(a, c)), []).extend(moved)
            neighbours[c].discard(b)
            neighbours[c].add(a)
            neighbours[a].add(c)
        neighbours[b] = set()
        return edges

    def length(edges):
        return float(graph.length[edges].sum())

    for small_only in (False, True):
        heap = [(-length(edges), a, b) for (a, b), edges in shared.items()]
        heapq.heapify(heap)
        while heap:
            negative, a, b = heapq.heappop(heap)
            if parent[a] != a or parent[b] != b:
                continue
            edges = shared.get((min(a, b), max(a, b)))
            if not edges or abs(length(edges) + negative) > 1e-9:
                continue  # entrada vieja: el borde compartido ha crecido y ya hay otra en la cola
            thin = min(area[a] / max(perimeter[a] ** 2, 1e-30), area[b] / max(perimeter[b] ** 2, 1e-30)) < LOOP_THIN
            small = min(area[a], area[b]) < small_fraction * total_area or thin
            if small_only and not small:
                continue
            if not small and curvature[a] + curvature[b] > curvature_limit:
                continue
            if not one_arc(edges):
                continue
            keep, gone = (a, b) if area[a] >= area[b] else (b, a)
            merge(keep, gone)
            for c in neighbours[keep]:
                heapq.heappush(heap, (-length(shared[(min(keep, c), max(keep, c))]), min(keep, c), max(keep, c)))
    seams = set()
    for (a, b), edges in shared.items():
        if find(a) != find(b):
            seams.update(edges)
    islands = len({find(c) for c in range(count)})
    return seams, islands
