# Three.js r180

`three-r180.cjs` is the dependency-free CommonJS build from
https://raw.githubusercontent.com/mrdoob/three.js/r180/build/three.cjs
(Three.js revision 180 / npm version 0.180.0).

Upstream SHA-256: `2980c5831824f46d79a39a93feb70dd851538ce5b5480a6463883b319022c51f`.

Source comments have been removed from the bundled copy, except its license
notice. Comments in embedded shaders have also been removed. Executable
JavaScript and shader logic are unchanged.

Bundled SHA-256: `0efb0851c96c39b0fb68cc32741da16020562583321a5637c605f78307ec3247`.

`THREE-LICENSE.txt` is the upstream MIT license, downloaded alongside it from
https://raw.githubusercontent.com/mrdoob/three.js/r180/LICENSE.
SHA-256: `bfe119ea4fd413f5f7ca3fcd63adb0c4a073ed39daa2fe7d3e6b769e21272601`.

`studio_renderer.py` embeds the build inside a local exports wrapper, followed
by our `studio-renderer.js`. The upstream source is available at the URL above.
The exported HTML needs no server, CDN, JavaScript build step or network access.
This is a display engine; the Python clearance check does not consume it.
