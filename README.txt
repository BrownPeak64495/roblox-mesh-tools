ROBLOX MESH TOOLS v8.8
======================

What's in here
  Setup.bat / setup.ps1       Installs the app to a folder you choose
  Start Mesh Downloader.bat   Opens the app without the Desktop icon
  MeshDownloader.ico          The app's icon
  RobloxMeshDownloader.ps1    The Mesh Downloader app
  MeshCollector.lua           The Studio plugin (the app installs it for you)
  mesh_tools_blender.py       Blender add-on: Send to Studio / receive from Studio
  blender_convert.py          used by Mesh Downloader to convert FBX / GLB / OBJ through Blender
  version.json                Used by the auto-updater

--------------------------------------------------
SETUP (once)
--------------------------------------------------
1. Download the zip from the GitHub page, right-click it > Extract All.
2. Double-click Setup.bat (SmartScreen? More info -> Run anyway).
3. Pick where to install - any drive, external drives are fine.
   Setup copies the app there and opens it. The app then:
   - adds a "Mesh Downloader" icon to your Desktop and Start menu
     (right-click it > Pin to taskbar if you like),
   - installs the Studio plugin into Studio's Plugins folder.
4. Paste your Open Cloud API key (Get Key opens the page). It saves itself.
5. Restart Studio. Plugins tab -> "Mesh Collector" and "Mesh Inserter".
6. First time the plugin talks to the app, Studio may ask about HTTP access
   to localhost - click ALLOW (localhost = your own PC).

If you still have MeshIdCollector.lua (v1) in the Plugins folder, delete it.
Only .lua plugin files belong in the Plugins folder.

--------------------------------------------------
WHERE THINGS GO  (inside the folder you installed to, e.g. your external drive)
--------------------------------------------------
  <name>.mesh / <Model>\<name>.mesh   downloaded meshes
  Models\                             downloaded model IDs + "Save model"
  Local Models\                       "Build local copy" results
  Make Local\                         drop .rbxmx files here to convert them

--------------------------------------------------
MESH COLLECTOR (Studio)  - tabs: Collector | Settings
--------------------------------------------------
Click any model/part - the cards update live, grouped by model.
  click a card          -> selects that part in Studio
  click a card's NAME   -> rename it (the file gets that name)
  click a model header  -> selects the whole model

Buttons:
  Send to Downloader   downloads the meshes AND their textures, and saves
                       each mesh's "look" (texture, SurfaceAppearance,
                       colour) so the Inserter can insert it textured
  Build local copy     copy of the model whose meshes load your .mesh files
                       (and downloaded textures), saved to Local Models.
                       Parts with a SpecialMesh (classic heads, hats):
                       Settings > Local copies, default Auto -
                         mesh with bones (dynamic heads) -> becomes a
                           MeshPart, so FaceControls and bones work; its
                           texture goes in a SurfaceAppearance set to
                           Overlay so the skin colour still shows through
                           - and when that picture is downloaded, Mesh
                           Downloader paints it over the part's colour into
                           a solid picture on your PC and uses that as
                           TextureID instead (fully local). Change the
                           head's Color (or Body Colors does) and it's
                           repainted by itself in a moment, while the plugin
                           and Mesh Downloader are running. Ctrl+Z / Ctrl+Y
                           undo/redo colour and picture together. The old
                           colour's picture is deleted as soon as you change
                           colour (Studio keeps showing it from memory, so
                           undo still works, and the file is made again on
                           undo / when a place that uses it opens).
                           (Settings > Local copies > "Fully local skin
                           colour" off = SurfaceAppearance with the Roblox
                           picture ID instead. SurfaceAppearances can't load
                           pictures from your PC - tested in two folders.)
                         everything else -> stays SpecialMesh, only the
                           mesh link changes, so it looks exactly the same
                       (or pick Keep SpecialMesh / Make MeshPart always)
  Save model           saves the selected model to Models
  Reset pivots         see PIVOTS below
  Restore pivots       puts the original pivots back
  Copy list / Open Inserter

--------------------------------------------------
MESH INSERTER (Studio)  - tabs: Library | Settings
--------------------------------------------------
MODELS - press + (or "Open" in the big view) to open a model: its card
         grows into a model view right where it was.
           left:  3D view - click a part to pick it (the name of the part
                  under the mouse shows at the top), click empty space for
                  the whole model, drag to rotate, scroll to zoom
           right: the picked part (mesh ID, size, path) + Insert part,
                  and the list of the model's meshes - click to pick,
                  drag one into the scene to place it
           top:   Insert model, X to close
         Picked part: X-ray fades the other parts; Outline keeps them and
         draws an outline (Settings > Model view; the outline can also be
         on in X-ray). Invisible parts like HumanoidRootPart are skipped,
         so you can click what's behind them.
MESHES - every downloaded .mesh ("textured" = its look was saved)
"When inserting: Keep pivots / Reset pivots" sits at the top.

Insert:  click Insert, or DRAG a card into the 3D view: the card lifts
out and follows the mouse, flies back when you leave the window, and the
object appears under your cursor - let go (or click) to place it,
right-click to cancel.

--------------------------------------------------
3D PREVIEWS (every card)
--------------------------------------------------
  click the preview  -> it grows into a big view (hover can do this too:
                        Settings > "Also open the big view on hover")
  big view buttons   -> Keep open, Insert, Open (models), X
  drag               -> rotate,  scroll -> zoom
  corner "//"        -> drag to resize the big view
While the mouse is over the big view, nothing behind it can be clicked or
scrolled. It shrinks back when the mouse leaves (unless Kept open).

--------------------------------------------------
PIVOTS
--------------------------------------------------
Settings > Pivots:
  Model centre:         Middle (centre of the box around the model)
                        or Average (average position of all its parts)
  Reset pivots changes: Model only | Parts only | Both
     Model only keeps each mesh's own pivot (its offset stays).
  Reset pivots when building / saving / inserting: on/off
The ORIGINAL pivots are saved on the objects as attributes, so
"Restore pivots" always puts them back - even after saving or inserting.

--------------------------------------------------
SETTINGS TAB (same in both windows)
--------------------------------------------------
Size:       UI scale (whole window), text size, card size, spacing,
            big preview size  - all sliders
Appearance: Theme (Studio / Dark / Classic grey / Midnight), accent
            colour, font, corner roundness, animation speed (or off)
Layout:     Grid boxes or List rows, details on cards, max items,
            Inserter details panel above/below the list
Previews:   open on hover (off by default) + hover wait, grow/shrink
            speed, ignore clicks right after it opens, spin + speed,
            lighting
Naming, Pivots, Blender, Collector options, Reset all settings

--------------------------------------------------
BLENDER -> STUDIO (no upload, no moderation)
--------------------------------------------------
Sends a mesh from Blender straight into Studio as a local .mesh file. It's
private and instant: nothing goes to Roblox.

Install the add-on (once):
  1. Blender > Edit > Preferences > Add-ons.
  2. Click the down-arrow (top right) > "Install from Disk..."
     (older Blender: the "Install..." button).
  3. Go to the folder you installed Mesh Downloader in and pick
     mesh_tools_blender.py. Tick the box next to
     "Roblox Mesh Tools - Send to Studio" if it isn't ticked.
  4. In the 3D view press N > "Roblox" tab.

Use it:
  1. Open Mesh Downloader (Install meshes into Studio + Listen for Studio
     plugin both on) and Roblox Studio with your place open.
  2. In Blender select your object(s) > "Send to Studio".
  3. Within about a second a MeshPart appears in Studio in the same spot as
     in Blender, with the texture plugged into Base Color.
  4. Change it in Blender and press Send again - the SAME part updates
     (anything you moved, turned or resized in Studio is kept).
  Live: turn it on and objects you've sent once resend by themselves after
     you stop changing them for "Wait" seconds.
  Unlink (chain button): the next send makes a new part instead.
  After Mesh Downloader updates, reinstall the add-on in Blender (same
  steps) to get its newest version - Blender keeps its own copy.

Options (Send to Studio > Options):
  Studs per metre   1 = a 2 m cube becomes 2 studs. Roblox's docs count
                    1 stud as 0.28 m, so 3.57 = real-world size.
  Flip texture vertically  on by default; turn off if the texture is
                    upside-down.
  Flip faces        turn on if the mesh looks inside-out.
  Face Roblox's front  on by default: Blender's front (-Y) becomes Roblox's
                    front (-Z), like Roblox's own character meshes.
  Apply modifiers, Send texture, Port.

Plugin settings (Settings tab > Blender): receive on/off, add new objects,
select on arrival, keep my Studio moves.

BONES: an object with an Armature (modifier or armature parent) is sent with
its bones and weights (.mesh version 7.00 - the same layout as Roblox's own
dynamic head, tested in Studio). Studio gets real Bone instances inside the
part, named like your Blender bones.
  - Each vertex can follow up to 4 bones (Roblox's limit). If Blender has
    more, the strongest 4 are kept and the panel tells you how many.
  - Pose the armature with Live on: the Bones in Studio move to match
    (only the pose is sent - quick). Playing the timeline streams it.
    "Send pose" sends it once by hand.
  - Selecting the armature and pressing Send sends the meshes it moves.
  - Face controls (dynamic faces) are not made yet - bones first.
MATERIAL (Options > Send material, on by default) - from the Principled BSDF
of the object's first material:
  - Base Color picture -> texture (or, with no picture, the part's Color)
  - Normal Map / Roughness / Metallic pictures and see-through (Alpha) are
    sent, but NOT shown yet: they need a SurfaceAppearance, and Studio's
    SurfaceAppearances won't load pictures from your PC (tested). Being
    tested: a second local folder (content\textures\meshtools).
  - Backface Culling off (Blender's default) -> DoubleSided, so thin cards,
    leaves and hair show from behind like in Blender
  - New parts use SmoothPlastic (Roblox's Plastic adds a faint pattern) and
    full detail at any distance
  Several materials with different pictures on one object: a MeshPart holds
  one picture, so each material becomes its own part ("Name (Material)").
  Pictures are sent as you see them in Blender - painted-but-unsaved ones too.
  UVs: the add-on uses the UV map the picture actually uses (its UV Map node,
  else the one with the camera icon in UV Maps), and bakes a Mapping node's
  scale / move / turn into the UVs. Pictures placed some other way
  (Generated / Object coordinates, Box projection, UDIM tiles) can't carry
  over - the status line says so; unwrap + bake them to a picture first.
  If you add your own SurfaceAppearance in Studio, it's left alone.
  Colours look different? Blender shows colours through a "View Transform"
  (AgX or Filmic by default) that Roblox doesn't use. To compare fairly:
  Render Properties > Color Management > View Transform = Standard.
  Procedural (node) textures have no picture to send - bake them first.
Each send gets a new number so Studio never shows an old cached copy; the
library keeps only the newest one, and Studio's folder keeps the last 3.

Several meshes on ONE armature (a character split into parts, each with its
own texture): select them all and Send. They go into one model named after
the armature, with ONE set of Bones (in one of the parts) that every part is
skinned to - so they bend together and the joints between them stay closed.
Tip: give the vertices along each seam the same weights in both meshes.
(Settings > Blender > "Meshes on one armature share one skeleton".)

UPDATES ARRIVE BY THEMSELVES:
  - Mesh Downloader checks for a new version when it opens and every few
    minutes while it's open (not while downloading or sending to Blender),
    then updates and restarts itself.
  - The Blender add-on (1.9+) updates itself from Mesh Downloader within a
    minute - no reinstalling.
  - Studio: turn on File > Studio Settings > "Reload plugins on file
    changed" once. Then the new plugin loads by itself; otherwise restart
    Studio when the banner says so.

WHERE NEW PARTS FROM BLENDER GO: in front of your Studio camera, standing on
whatever surface is there (Blender's floor = that surface). Everything sent
together, and every part of one rig, keeps its place relative to the rest.
Resends update the part where it is. Off: Settings > Blender > "Put new parts
from Blender where I'm looking" (then they go to Blender's position).

--------------------------------------------------
FBX / GLB / OBJ -> STUDIO (no upload, no opening Blender)
--------------------------------------------------
  Drag .fbx .glb .gltf .obj .dae .stl .ply or .blend files onto Mesh
  Downloader (or click "Convert FBX / GLB / OBJ to Studio..."). Blender runs
  hidden in the background, opens the file and sends every mesh to Studio
  like Send to Studio does: textures, bones and weights included.
  - Needs Blender installed. It's found by itself (Program Files, Steam, or
    what opens .blend files); if not, it asks you for blender.exe once.
  - Studio must be open with the plugin (Settings > Blender > receive on).
  - Converting the same file again updates the same parts in Studio.
  - The log says what was sent, or why not.

--------------------------------------------------
STUDIO -> BLENDER (and keeping both in sync)
--------------------------------------------------
  1. Blender: the Roblox panel (N key > Roblox) > "Receive from Studio" on
     (on by default). Mesh Downloader must be open.
  2. Studio: select parts (MeshParts, or parts with a SpecialMesh - a whole
     model works too) > toolbar "Send to Blender".
  3. They appear in Blender in the same place and size, with their picture,
     colour and see-through spots set up like Roblox draws them:
       - SpecialMesh / painted dynamic head / SurfaceAppearance Overlay:
         the part colour shows through the see-through spots (a Mix node -
         change its colour and Studio repaints the part)
       - SurfaceAppearance Transparency: see-through stays see-through
       - rigged meshes come with an armature + vertex groups
  4. They stay linked both ways (Live turns on in Blender by itself):
       - move / turn / resize / recolour the part in Studio -> Blender follows
       - edit it in Blender -> the part in Studio updates
     A Ctrl+D copy in Studio isn't linked. Turn the Studio side off in
     Settings > Blender > "Keep parts I send to Blender in sync".
  Meshes that aren't downloaded yet are downloaded first (needs your API
  key). Blender can also open .mesh files directly: File > Import >
  Roblox Mesh (.mesh) - any version, Draco-compressed ones too.
  RIGS: select a character (or any part of it) > Send to Blender. One
  armature comes with it (a bone per Motor6D joint, plus its Bones) and
  every part is attached to it: skinned meshes keep their weights, other
  parts follow the bone of the part they hang on (clothing and accessories
  follow the part they're welded to). Pose the armature and it all moves.
  Plain parts (blocks, balls, cylinders, wedges, the default head) go to
  Blender as their shapes. New things from Studio land
  on the floor in the middle of your 3D view, and everything in one send
  stays together. Sending back puts them where they were in Studio. Things
  already in the file stay where they are. (Options > "Put things from
  Studio where I'm looking".)
  BONES are kept as they are in Studio: position, rotation, parent and
  weights. Bones that are parented but not joined stay that way (a gap, with
  Blender's dashed line to the parent). Every bone is drawn separate,
  pointing the way it does in Roblox. (Options > "Draw joints through their
  part" draws shoulder to elbow etc. instead; the data stays the same.) Two different bones with one name become
  "Name" and "Name_2". Face bones that only exist inside a dynamic head's
  mesh are added to the armature. Sent back, your original Bones are reused.
  Classic R6 arms, legs and torso arrive with their 45-degree bevels (or as
  their package body part), not as plain blocks. Sending a model again
  rebuilds objects an older add-on made, weights included. The status line
  says how many bones a mesh has weights for.
  FROM THE INSERTER: "To Blender" on a mesh, a model or the parts you picked
  sends it straight from the library - nothing is put in the place. Press
  Send to Studio in Blender when you want it there.
  WHAT GOES ALONG: Settings > Send to Blender (bones, textures, clothes and
  faces, plain parts, accessories).
  CLOTHES: shirt, pants, T-shirt and face are put on the character's body
  parts, over the skin colour. The pictures are downloaded first (needs your
  API key). Classic R6 limbs use the normal shirt-template layout as UVs.
  YOUR ORIGINALS ARE SAFE: Blender only sends back objects you really edited
  or moved (not posed or selected). A changed part keeps its rotation,
  joints and attachments, and a copy of the original goes to ServerStorage >
  "Mesh Tools originals" first (can be turned off).
  SPREAD WEIGHT (Blender, Roblox panel, in Edit or Weight Paint mode): pick
  the bone's vertex group, select the middle vertices, click "Spread weight
  from selection" and scroll. Full in the middle, fading out along the surface
  (never through to the other side). The bone's parent takes the rest of the
  weight, so the fade also shows in Roblox. Click = keep, right-click =
  cancel, C = clear that bone's old paint, Shift+scroll = small steps.
  CLEAN QUADS, SAME TEXTURE (REMESH)
  In Blender: click your mesh in Object Mode > Roblox tab > "Remesh to clean
  quads (keep UVs)" > choose how many faces > OK. The mesh gets new, evenly
  laid out square faces. Its UVs, texture, materials, shading and bone weights
  are put back on. Small pieces such as eyes stay as they were. The old mesh
  stays in the scene as a hidden "(before remesh)" copy. A mesh with shape
  keys can't be remeshed.

  RIG WITHOUT ITS MESHES (e.g. an .rbxm whose meshes are gone) + the shapes
  from somewhere else (an .obj):
    1. Studio: insert the .rbxm, select the model > toolbar "Send to
       Blender". Blender gets an armature: one bone per part (from its
       Motor6D joints) plus any Bones.
    2. Blender: File > Import > Wavefront (.obj).
    3. Select all the .obj pieces, then Shift+click the rig last.
    4. Roblox panel > "Attach meshes to rig". It lines the pieces up with the
       rig's parts (by name - so keep the .obj names like Head, UpperTorso;
       any size / facing is fixed for you) and binds each piece to its bone.
       Press F9 right after for options: Stiff pieces / Smooth (one body
       that bends) / turn off lining up.
    5. Pose the rig to check, then select the pieces > Send to Studio.
  Once you've changed a part in Blender, Studio's undo won't rebuild it in
  Blender from the older mesh - send it again from Blender instead.

OPEN VIEW (Mesh Inserter): click a card's preview - it opens right there in
the list (meshes and models). In it:
  - click a part (plain parts / default limbs too), Shift+click to add more,
    or drag a box around parts; right-drag turns the view, scroll zooms
  - Insert model / Insert part / Insert N parts
  - Scale (models): what it was saved at - type 1 to insert a model saved at
    0.9 back at normal size; Reset goes back to the saved scale
  - click the name to rename it (models: the file is renamed too)
  - trash icon > Sure? deletes it (to the Recycle Bin)
DELETE (Mesh Inserter): pick a card > Delete > click again to confirm.
The files go to the Recycle Bin (restore them from there if you change your
mind - Mesh Downloader puts them back into Studio when it next syncs).

--------------------------------------------------
IMPORT .OBJ (in the Studio plugin)
--------------------------------------------------
Hidden by default (the Blender add-on does all of this and more). Turn it on
in Settings > Blender > "Show the Import .obj button (Inserter)".
Mesh Inserter > "Import .obj" (next to Refresh):
  1. Pick one or more .obj files. Pick the .mtl and the texture picture
     (.png / .jpg) at the same time if you have them (Ctrl+click).
  2. Each .obj is turned into a .mesh inside Studio, saved by Mesh
     Downloader, and inserted in front of the camera as a local MeshPart,
     with its texture. Nothing is uploaded.
  3. They also show up in the Inserter library for later.
Notes: OBJ from Blender's default export already faces the right way. Only
the shape + material (no bones - use the Blender add-on for those). From the
.mtl: map_Kd (colour picture), map_Bump / norm (normal picture), d / Tr /
map_d (see-through -> both sides shown), Kd (colour). Pictures are matched by
the names in the .mtl; with one .obj and one picture it just uses that one.

--------------------------------------------------
APP OPTIONS
--------------------------------------------------
  Center origin of saved .mesh files - the named .mesh files in your save
    folder get their origin moved to the middle of the mesh (static meshes
    only; skinned meshes are left alone so bones still line up). The copy
    Studio uses is never changed.
  Install meshes into Studio - needed for local copies and the Inserter.

--------------------------------------------------
AUTOMATIC UPDATES
--------------------------------------------------
Every time the app starts it:
  - re-installs the Studio plugin if it changed (BOTH the app and the
    plugin update - restart Studio to load a new plugin), and
  - if an Update source is set (Advanced Settings), checks it for a newer
    version, downloads it, replaces its own files and restarts.

The Update source is already set to:
  https://raw.githubusercontent.com/BrownPeak64495/roblox-mesh-tools/main
New versions are pushed there, and the app installs them on its own the next
time it opens (then restart Studio to load a new plugin version).
"Check for updates" in Advanced Settings checks right away.

The Studio plugin also checks when you open its window (and every 30 min).
If there's a newer version it shows a banner at the top: open Mesh
Downloader (it updates itself + the plugin), then restart Studio.
The first time, Studio asks to allow raw.githubusercontent.com - click Allow.

--------------------------------------------------
LIMITS
--------------------------------------------------
 - Installed on an external drive? Plug it in before opening the app.
   Studio's own copies of your meshes (in its content folder) stay on C:
   - Studio can only load local meshes from there. Settings + your
   encrypted API key also stay in AppData (tiny).
 - Local meshes (rbxasset://) only load in Studio on a PC that has the
   files. Players in a published game will NOT see them.
 - Studio updates wipe its content folder; the app re-installs the meshes
   when it starts and every minute while open.
 - Saving/inserting models through the plugin needs Studio's
   SerializationService. If your Studio doesn't have it, the plugin tells
   you and you can use right-click > Save to File / drag files in instead.

--------------------------------------------------
ERRORS
--------------------------------------------------
401  Key problem: wrong key, missing legacy-asset:manage, or IP not allowed.
403  Private, paid, or taken-down asset - can't be downloaded.
404  Wrong ID, or deleted.
429  Too many requests - the app retries automatically.
"port 47820 is busy"  Another copy of the app is already open.

Reminder: using someone else's mesh outside Roblox needs their permission.
