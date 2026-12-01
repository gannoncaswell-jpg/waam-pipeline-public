
(function (global) {
  "use strict";
  const meshes = new Map(), scenes = new Map();
  let rendererPromise = null, mode = "auto", light = false;
  try { mode = global.localStorage.getItem("waamPreviewDetail") || "auto"; } catch (_) {}
  if (!["auto", "full", "light"].includes(mode)) mode = "auto";
  function choose(value) {
    mode = value;
    light = mode === "light" || (mode === "auto" &&
      global.matchMedia("(pointer: coarse)").matches && global.matchMedia("(max-width: 800px)").matches);
  }
  choose(mode);
  function url(key) {
    if (!/^(three|renderer|robot|robotbin|scene)-[a-f0-9]{64}$/.test(key)) throw new Error("Invalid preview asset");

    const q = new URLSearchParams({visual: key});
    const token = new URLSearchParams(global.location.search).get("k");
    if (token) q.set("k", token);
    return "/?" + q;
  }



  const ready = () => !!(global.WaamThree && global.WaamRenderer);
  function renderer(keys) {
    if (ready()) return Promise.resolve();
    if (!rendererPromise) rendererPromise = new Promise((resolve, reject) => {
      const scripts = keys.map(key => {
        const script = global.document.createElement("script");
        script.async = false;
        script.src = url(key);
        script.onerror = () => { scripts.forEach(s => s.remove()); reject(new Error("Preview download failed")); };
        return script;
      });
      scripts[scripts.length - 1].onload = () =>
        ready() ? resolve() : reject(new Error("Preview renderer unavailable"));
      scripts.forEach(script => global.document.head.appendChild(script));
    }).catch(error => { rendererPromise = null; throw error; });
    return rendererPromise;
  }


  function unpack(buffer) {
    if (new Uint8Array(new Uint16Array([1]).buffer)[0] !== 1) throw new Error("Preview needs a little-endian device");
    const n = new DataView(buffer).getUint32(0, true), start = 4 + n;
    const head = JSON.parse(new global.TextDecoder().decode(new Uint8Array(buffer, 4, n)));
    if (!head.meshes) return null;
    const out = {};
    for (const {name, triangles, byte, ...meta} of head.meshes)
      out[name] = {...meta, tris: new Float32Array(buffer, start + byte, triangles * 9)};
    return out;
  }
  function load(cache, key) {
    if (!cache.has(key)) {
      const binary = !key.startsWith("robot-");
      const pending = global.fetch(url(key), {credentials: "same-origin"})
        .then(response => {
          if (!response.ok) throw new Error("Preview download failed");
          return binary ? response.arrayBuffer().then(unpack) : response.json();
        })
        .catch(error => { cache.delete(key); throw error; });

      cache.set(key, pending);
      if (cache.size > 2) cache.delete(cache.keys().next().value);
    } else {
      const cached = cache.get(key);
      cache.delete(key); cache.set(key, cached);
    }
    return cache.get(key);
  }



  async function furniture(scene) {
    if (!scene || !scene.mesh_asset || !scene.meshes) return;
    const target = scene.meshes, o = scene.origin;
    let data;
    try { data = await load(scenes, scene.mesh_asset); }
    catch (error) { if (light) return; throw error; }
    for (const name in target) {
      const source = data[name] && data[name].tris;
      if (!source || target[name].length) continue;
      const out = new Float32Array(source.length);
      for (let i = 0; i < out.length; i += 3) {
        out[i] = source[i] - o[0]; out[i + 1] = source[i + 1] - o[1]; out[i + 2] = source[i + 2] - o[2];
      }
      target[name] = out;
    }
  }
  async function robotMeshes(robot) {
    if (!robot || !robot.mesh_asset) return;
    if (light) { robot.meshes = null; return; }
    const data = await load(meshes, robot.mesh_bin || robot.mesh_asset);

    robot.meshes = light ? null : data;
  }


  async function hydrate(state) {
    await Promise.all([furniture(state.scene), robotMeshes(state.robot)]);
  }
  global.WaamAssets = {
    get light() { return light; }, get mode() { return mode; }, hydrate,
    furniture: state => furniture(state.scene),


    setMode(value, persist = true) {
      choose(["auto", "full", "light"].includes(value) ? value : "auto");
      if (!persist) return;
      try { global.localStorage.setItem("waamPreviewDetail", mode); } catch (_) {}
    },
    async prepare(state, key) {
      if (light) { await hydrate(state); return; }
      await Promise.all([renderer(key), hydrate(state)]);
    }
  };
})(window);
