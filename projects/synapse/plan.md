# Plan: Constellation Center Index + 3D File Visualization

## Goal
1. A **single glowing orb at the center** of every scene that indexes all files (reference nodes) in the cluster.
2. In **constellation mode**, this orb represents an **assembly** of all files across every cluster.
3. **Files visualized in 3D space**: uploaded images appear as billboards near their reference nodes.
4. The center index is **linked to all files** via visible edges.

## Architecture Decision
- **No DB schema changes.** The center node is injected synthetically at the API layer.
- **No persistent center node.** It exists only in the JSON payload, keeping the graph model pure.
- Reference `image_url` is computed on-the-fly by parsing the reference note's frontmatter to extract the `stored` filename.
- The center node (`__index__`) is rendered through the **existing `InstancedMesh`** (no extra raycasting plumbing) but receives special scale/color treatment and its own `pointLight`.

---

## Phase 1 — Backend

### 1.1 `synapse/api/schemas.py`
Add optional fields to `GraphNode`:
- `source_ref: Optional[str] = None`
- `image_url: Optional[str] = None`

### 1.2 `synapse/api/routes.py`
Modify `_graph_payload`:
- Return `(nodes, edges, ref_ids)` where `ref_ids` is a list of reference note IDs.
- For every `reference` node, do a lightweight DB lookup (`repos.notes.get(nid)`) and regex-extract `stored:` and `original:` from the note's markdown frontmatter.
- If the original/stored filename is an image (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.svg`), set `image_url = f"/files/{stored_name}"` on the `GraphNode`.

Modify `get_graph`:
- **Single wiki**: after `_graph_payload`, append one synthetic node:
  - `id="__index__"`, `kind="index"`, `label="{wiki_name} Index"`
  - `degree = len(refs)`
  - Add `index` edges from `__index__` to every reference node (weight 0.5).
- **`__all__` (constellation)**: after merging per-wiki payloads, append one synthetic node:
  - `id="__index__"`, `kind="index"`, `label="Assembly"`
  - `degree = total_refs`
  - Add `index` edges from `__index__` to every reference node across all wikis.

### 1.3 Tests
Update `test_api.py` and `test_wikis.py` to expect the extra `__index__` node and `index` edges in graph responses.

---

## Phase 2 — Frontend

### 2.1 `web/src/lib/api.ts`
Extend `GraphNode`:
```ts
source_ref?: string;
image_url?: string;
```

### 2.2 `web/src/components/SynapseGraph3D.tsx`

**Layout (`buildLayout`):**
- If `data.nodes` contains `__index__`, force its position to `(0, 0, 0)`.

**Colors:**
- Add `C.index = new THREE.Color('#ffd96e')` (gold, same as fire for cohesion).
- Add `C.center = new THREE.Color('#ffffff')` (bright white for the orb core).

**Edge colors:**
- Add `case 'index': return C.index;` to `edgeColor()`.

**Center node treatment in `useFrame`:**
- Detect `n.kind === 'index'`:
  - Scale: 2.5 (pulsing ±0.3 with slow sine wave).
  - Color: bright white, with additive bloom glow.
  - Halo: always visible, large breathing ring.
  - Do NOT participate in idle micro-pulses (skip scheduling pulses for the index).

**Point light:**
- Add a `<pointLight position={[0, 0, 0]} intensity={1.2} color="#ffd96e" distance={40} />` inside `GraphScene` to cast real light on nearby nodes.

**Image billboards:**
- Create a small sub-component `FileImage({ url, position, baseScale })` using `@react-three/drei`'s `Billboard` + `useTexture`.
- In `GraphScene`, map over `data.nodes.filter(n => n.image_url)` and render one `FileImage` per image reference, positioned slightly above the node (`pos.y + nodeScale * 2.5`).
- Scale the plane to `baseScale * 3` with correct aspect ratio from loaded texture.

**Center tooltip:**
- In the pinned card section, detect `pinnedNode.kind === 'index'`.
- Render a special card titled "Index" (or "Assembly" in constellation mode).
- List all `reference` nodes as clickable rows (file name + link count).
- Clicking a row navigates to that note via `onSelect`.

**Raycasting:**
- No changes needed — `__index__` is inside the `InstancedMesh`, so existing raycasting works.

### 2.3 `web/src/pages/Graph.tsx`
- Update the single-wiki legend to add:
  - `index` dot (glowing gold)
- Update the constellation legend to add:
  - `assembly` dot (glowing gold)

---

## Phase 3 — Verification
- Run backend tests (`pytest server/tests/test_api.py server/tests/test_wikis.py`).
- Start the dev server, open the graph view.
- Upload an image file via the Upload page.
- Verify:
  1. Center orb appears and pulses.
  2. Edges connect center to the new reference node.
  3. Clicking the center shows a list of files.
  4. The image thumbnail appears near the reference node.
  5. Switch to Constellation mode — the center label reads "Assembly".

---

## Files to Modify
| File | What |
|------|------|
| `server/synapse/api/schemas.py` | Add `image_url`, `source_ref` to `GraphNode` |
| `server/synapse/api/routes.py` | Inject `__index__` node & edges; compute `image_url` |
| `server/tests/test_api.py` | Expect `__index__` in graph response |
| `server/tests/test_wikis.py` | Expect `__index__` in merged graph response |
| `web/src/lib/api.ts` | Extend `GraphNode` type |
| `web/src/components/SynapseGraph3D.tsx` | Center orb logic, image billboards, index tooltip |
| `web/src/pages/Graph.tsx` | Legend updates |

## Risk & Mitigation
- **Frontmatter parsing overhead**: Only runs for `reference` nodes (typically few) and only on graph cache miss. Regex extraction is O(content length) but content is small for refs.
- **Texture loading failures**: `useTexture` is wrapped in a component; if the image 404s, the component can fallback to invisible.
- **Test breakage**: The two backend tests assert node counts. We'll update assertions to account for the synthetic `__index__` node.
