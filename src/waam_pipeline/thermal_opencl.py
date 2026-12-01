from __future__ import annotations

from dataclasses import dataclass
import math
import os
import sys
import time

import numpy as np

from .thermal import GoldakHistory


class OpenCLUnavailable(RuntimeError):
    pass


class OpenCLRuntimeError(RuntimeError):
    pass


def _opencl():
    try:
        import pyopencl as cl
    except ImportError as exc:
        raise OpenCLUnavailable("The offline GPU prototype requires PyOpenCL") from exc
    return cl


def _device_info(cl, platform, device):
    config = int(device.double_fp_config)
    is_gpu = bool(int(device.type) & int(cl.device_type.GPU))
    return {
        "platform": str(platform.name).strip(),
        "name": str(device.name).strip(),
        "vendor": str(device.vendor).strip(),
        "version": str(device.version).strip(),
        "driver_version": str(device.driver_version).strip(),
        "is_gpu": is_gpu,
        "fp64": bool(config),
        "double_fp_config": config,
        "global_mem_bytes": int(device.global_mem_size),
        "available": bool(device.available),
        "compiler_available": bool(device.compiler_available),
        "usable": is_gpu and bool(config) and bool(device.available) and bool(device.compiler_available),
    }


def _devices():
    cl = _opencl()
    try:
        return [(platform, device) for platform in cl.get_platforms() for device in platform.get_devices()]
    except cl.Error as exc:
        raise OpenCLUnavailable(f"OpenCL device enumeration failed: {exc}") from exc


def available_devices():


    try:
        cl = _opencl()
        return [_device_info(cl, platform, device) for platform, device in _devices()]
    except OpenCLUnavailable:
        return []


_KERNEL_SOURCE = r"""
#pragma OPENCL EXTENSION cl_khr_fp64 : enable
#pragma OPENCL FP_CONTRACT OFF

double decode(double energy, __global const double *knots,
              __global const double *integrals, __global const double *capacities,
              __global const double *slopes, int nk, double offset, int *bad) {
    double u = energy + offset;
    if (!isfinite(u) || u < integrals[0] - 1e-10 || u > integrals[nk-1] + 1e-10) {
        *bad = 1;
        return NAN;
    }
    u = clamp(u, integrals[0], integrals[nk-1]);
    int lo = 0, hi = nk;
    while (lo < hi) {
        int m = (lo + hi) / 2;
        if (integrals[m] <= u) lo = m + 1; else hi = m;
    }
    int i = clamp(lo - 1, 0, nk - 2);
    double du = u - integrals[i];
    double root = sqrt(fmax(0.0, capacities[i]*capacities[i] + 2.0*slopes[i]*du));
    return knots[i] + 2.0*du / (capacities[i] + root);
}

double conductivity(double t, __global const double *temps,
                    __global const double *values, int n) {
    if (t <= temps[0]) return values[0];
    if (t >= temps[n-1]) return values[n-1];
    int lo = 0, hi = n;
    while (lo < hi) {
        int m = (lo + hi) / 2;
        if (temps[m] <= t) lo = m + 1; else hi = m;
    }
    int i = clamp(lo - 1, 0, n - 2);
    double slope = (values[i+1] - values[i]) / (temps[i+1] - temps[i]);
    return values[i] + slope * (t - temps[i]);
}

__kernel void material_field(int n, __global const double *u,
    __global const double *knots, __global const double *integrals,
    __global const double *capacities, __global const double *slopes,
    int nk, double offset, __global const double *temps,
    __global const double *conductivities, int nt, __global double *temperature,
    __global double *k, __global int *invalid) {
    int i = get_global_id(0); if (i >= n) return;
    int bad = 0;
    double t = decode(u[i], knots, integrals, capacities, slopes, nk, offset, &bad);
    temperature[i] = t;
    k[i] = conductivity(t, temps, conductivities, nt);
    invalid[i] = bad;
}

__kernel void face_rates(int n, __global const int *ei, __global const int *ej,
    __global const double *area, __global const double *di,
    __global const double *dj, __global const uchar *active,
    __global const double *temperature, __global const double *k,
    __global double *conductance, __global double *flux) {
    int e = get_global_id(0); if (e >= n) return;
    int i = ei[e], j = ej[e];
    double g = 0.0, f = 0.0;
    if (active[i] && active[j]) {
        g = area[e] / (di[e] / (2.0*k[i]) + dj[e] / (2.0*k[j]));
        f = g * (temperature[j] - temperature[i]);
    }
    conductance[e] = g; flux[e] = f;
}

__kernel void cell_rates(int n, __global const int *neighbors,
    __global const double *conductance, __global const double *flux,
    __global const double *temperature, __global const double *exposed,
    __global const double *contact, __global const double *volume,
    double ambient, double convection, double emissivity, double bottom,
    double minimum_capacity, __global double *power, __global double *losses,
    __global double *rate) {
    int i = get_global_id(0); if (i >= n) return;
    double fp = 0.0, fm = 0.0, gp = 0.0, gm = 0.0;
    for (int axis = 0; axis < 3; ++axis) {
        int ep = neighbors[6*i+axis], em = neighbors[6*i+3+axis];
        if (ep >= 0) { fp += flux[ep]; gp += conductance[ep]; }
        if (em >= 0) { fm += flux[em]; gm += conductance[em]; }
    }
    double t = temperature[i], sigma = 5.670374419e-8;
    double tk = t + 273.15, ak = ambient + 273.15;

    losses[i] = exposed[i] * (convection*(t-ambient)
                 + emissivity*sigma*(pow(tk, 4.0)-pow(ak, 4.0)))
                 + contact[i]*bottom*(t-ambient);
    double outgoing = gp + gm;
    outgoing += exposed[i]*(convection + 4.0*emissivity*sigma*pow(t+293.15, 3.0))
                 + contact[i]*bottom;
    power[i] = fp - fm;
    rate[i] = outgoing / (volume[i]*minimum_capacity);
}

__kernel void source_field(int n, __global const double *points,
    __global const double *volume, __global const uchar *active,
    double cx, double cy, double cz, double dx, double dy,
    double lateral, double depth_axis, double front, double rear,
    double front_fraction, double net_power, double pi15,
    __global double *source, __global double *density) {
    int i = get_global_id(0); if (i >= n) return;
    double x = points[3*i]-cx, y = points[3*i+1]-cy;
    double depth = cz-points[3*i+2];
    double along = x*dx+y*dy, transverse = -x*dy+y*dx;
    double c = along >= 0.0 ? front : rear;
    double f = 2.0*(along >= 0.0 ? front_fraction : 1.0-front_fraction);
    double norm = 6.0*sqrt(3.0)*f*net_power / (pi15*lateral*depth_axis*c);
    double a = along/c, b = transverse/lateral, d = depth/depth_axis;
    double raw = depth >= 0.0 ? norm*exp(-3.0*(a*a+b*b+d*d)) : 0.0;
    double p = raw*volume[i]*(double)active[i];
    source[i] = p; density[i] = p/volume[i];
}

__kernel void normalize_source(int n, double captured,
    __global const double *volume, __global double *source, __global double *density) {
    int i = get_global_id(0); if (i >= n) return;
    double p = source[i]/captured;
    source[i] = p; density[i] = p/volume[i];
}

__kernel void update_field(int n, double dt, __global double *u,
    __global const double *power, __global const double *losses,
    __global const double *source, __global const double *volume,
    __global const double *knots, __global const double *integrals,
    __global const double *capacities, __global const double *slopes,
    int nk, double offset, __global double *temperature, __global int *invalid) {
    int i = get_global_id(0); if (i >= n) return;
    double energy = u[i] + (power[i]-losses[i]+source[i])*dt/volume[i];
    u[i] = energy;
    int bad = 0;
    temperature[i] = decode(energy, knots, integrals, capacities, slopes, nk, offset, &bad);
    invalid[i] = bad;
}



__kernel void partial_stats(int n, __global const double *value,
    __global const double *other, __global const int *invalid,
    __global double *partial) {
    int i = get_global_id(0), l = get_local_id(0), group = get_group_id(0);
    __local double vmin[256], vmax[256], vsum[256], omax[256], osum[256], bad[256];
    double v = i < n ? value[i] : 0.0;
    double o = i < n ? other[i] : 0.0;
    vmin[l] = i < n ? v : INFINITY; vmax[l] = i < n ? v : -INFINITY;
    vsum[l] = v; omax[l] = i < n ? o : -INFINITY; osum[l] = o;
    bad[l] = i < n ? (double)invalid[i] : 0.0;
    barrier(CLK_LOCAL_MEM_FENCE);
    for (int stride = 128; stride > 0; stride /= 2) {
        if (l < stride) {
            vmin[l] = fmin(vmin[l], vmin[l+stride]); vmax[l] = fmax(vmax[l], vmax[l+stride]);
            vsum[l] += vsum[l+stride]; omax[l] = fmax(omax[l], omax[l+stride]);
            osum[l] += osum[l+stride]; bad[l] = fmax(bad[l], bad[l+stride]);
        }
        barrier(CLK_LOCAL_MEM_FENCE);
    }
    if (l == 0) {
        partial[6*group] = vmin[0]; partial[6*group+1] = vmax[0];
        partial[6*group+2] = vsum[0]; partial[6*group+3] = omax[0];
        partial[6*group+4] = osum[0]; partial[6*group+5] = bad[0];
    }
}

__kernel void finish_stats(int groups, __global const double *partial,
                          __global double *result) {
    double mn = INFINITY, mx = -INFINITY, sum = 0.0, omx = -INFINITY, osum = 0.0, bad = 0.0;
    for (int i = 0; i < groups; ++i) {
        mn = fmin(mn, partial[6*i]); mx = fmax(mx, partial[6*i+1]); sum += partial[6*i+2];
        omx = fmax(omx, partial[6*i+3]); osum += partial[6*i+4]; bad = fmax(bad, partial[6*i+5]);
    }
    result[0]=mn; result[1]=mx; result[2]=sum; result[3]=omx; result[4]=osum; result[5]=bad;
}
"""


class OpenCLRuntime:


    def __init__(self, device_match=None, *, wait_mode="cooperative"):
        if wait_mode not in ("cooperative", "blocking"):
            raise ValueError("wait_mode must be 'cooperative' or 'blocking'")
        cl = _opencl()
        if os.environ.get("PYOPENCL_BUILD_OPTIONS", "").strip():
            raise OpenCLUnavailable("PYOPENCL_BUILD_OPTIONS must be empty for the strict FP64 prototype")
        if device_match is not None and (not isinstance(device_match, str) or not device_match.strip()):
            raise ValueError("device_match must be a non-empty GPU name substring")
        choices = []
        for platform, device in _devices():
            info = _device_info(cl, platform, device)
            description = " ".join(str(info[key]) for key in ("platform", "vendor", "name")).casefold()
            if info["usable"] and (device_match is None or device_match.casefold() in description):
                choices.append((device, info))
        if len(choices) != 1:
            raise OpenCLUnavailable(f"Select exactly one available FP64 GPU; matched {len(choices)} devices")
        self.cl, self.device = cl, choices[0][0]
        self.wait_mode = wait_mode
        self.wait_poll_s = 0.0002
        self.device_info = choices[0][1]
        self.metadata = dict(self.device_info)
        self.metadata.update(wait_mode=wait_mode, wait_poll_s=self.wait_poll_s)
        if int(self.device.max_work_group_size) < 256:
            raise OpenCLUnavailable("The FP64 GPU must support 256-thread work groups")
        try:
            self.context = cl.Context(devices=[self.device])
            self.queue = cl.CommandQueue(self.context, device=self.device)


            self.program = cl.Program(self.context, _KERNEL_SOURCE).build(
                options=["-cl-std=CL1.2"], cache_dir=False)
            self.kernels = {name: cl.Kernel(self.program, name) for name in (
                "material_field", "face_rates", "cell_rates", "source_field", "normalize_source",
                "update_field", "partial_stats", "finish_stats")}
        except cl.Error as exc:
            raise OpenCLRuntimeError(f"OpenCL FP64 program build failed: {exc}") from exc

    def finish(self):
        if self.wait_mode == "blocking":
            self.queue.finish()
        else:
            self._wait_event(self.cl.enqueue_marker(self.queue))

    def _wait_event(self, event):


        if self.wait_mode == "blocking":
            event.wait()
            return
        self.queue.flush()
        while True:
            status = int(event.command_execution_status)
            if status <= int(self.cl.command_execution_status.COMPLETE):
                event.wait()
                return
            time.sleep(self.wait_poll_s)

    def _copy(self, destination, source):


        if self.wait_mode == "blocking":
            return self.cl.enqueue_copy(self.queue, destination, source, is_blocking=True)
        event = self.cl.enqueue_copy(self.queue, destination, source, is_blocking=False)
        self._wait_event(event)
        return event

    def _buffer(self, host, dtype=None):
        array = np.ascontiguousarray(host, dtype=dtype)


        if array.nbytes == 0:
            array = np.zeros(1, dtype=array.dtype)
        if self.wait_mode == "blocking":
            return self.cl.Buffer(self.context, self.cl.mem_flags.READ_ONLY | self.cl.mem_flags.COPY_HOST_PTR,
                                  hostbuf=array)
        buffer = self.cl.Buffer(self.context, self.cl.mem_flags.READ_ONLY, array.nbytes)
        self._copy(buffer, array)
        return buffer

    def _allocate(self, nbytes):
        return self.cl.Buffer(self.context, self.cl.mem_flags.READ_WRITE, max(1, nbytes))

    def _call(self, name, count, *args, local=None):
        return self.kernels[name](self.queue, (max(1, int(count)),), local, *args)


@dataclass
class _DeviceGrid:

    buffers: dict

    @classmethod
    def create(cls, h):
        r = h.runtime
        values = {name: getattr(h, name) for name in (
            "points", "volume", "areas", "thickness_i", "thickness_j", "contact_area")}
        values.update({name: getattr(h.material, name) for name in (
            "knots", "integrals", "capacities", "slopes", "temperatures", "conductivities")})
        buffers = {name: r._buffer(value, np.float64) for name, value in values.items()}
        buffers.update({name: r._buffer(getattr(h, name), np.int32) for name in ("ei", "ej")})
        neighbors = np.full((h.size, 6), -1, dtype=np.int32)
        ids = np.arange(h.size).reshape(h.shape)
        start = 0
        for axis in range(3):
            left, right = [slice(None)] * 3, [slice(None)] * 3
            left[axis], right[axis] = slice(None, -1), slice(1, None)
            a, b = ids[tuple(left)].ravel(), ids[tuple(right)].ravel()
            edges = np.arange(start, start + len(a), dtype=np.int32)
            neighbors[a, axis], neighbors[b, axis + 3] = edges, edges
            start += len(a)
        buffers["neighbors"] = r._buffer(neighbors)
        return cls(buffers)


class _DeviceState:
    def __init__(self, h):
        self.runtime = h.runtime
        self.n = h.size
        self.groups = (self.n + 255) // 256
        self.global_size = self.groups * 256
        r = self.runtime
        self.buffers = {name: r._allocate(8 * self.n) for name in (
            "u", "exposed", "temperature", "k", "power", "losses", "rate", "source", "density", "zeros")}
        self.buffers["active"] = r._allocate(self.n)
        self.buffers["invalid"] = r._allocate(4 * self.n)
        self.buffers["conductance"] = r._allocate(8 * max(1, len(h.ei)))
        self.buffers["flux"] = r._allocate(8 * max(1, len(h.ei)))
        self.buffers["partial"] = r._allocate(8 * self.groups * 6)
        self.buffers["stats"] = r._allocate(8 * 6)
        r._copy(self.buffers["zeros"], np.zeros(self.n, dtype=np.float64))

    def upload(self, h):
        r, d = self.runtime, self.buffers
        for name, host in (("u", np.ascontiguousarray(h.u, dtype=np.float64)),
                           ("active", np.ascontiguousarray(h.active, dtype=np.uint8)),
                           ("exposed", np.ascontiguousarray(h.exposed, dtype=np.float64))):
            r._copy(d[name], host)
        r._copy(d["invalid"], np.zeros(self.n, dtype=np.int32))

    def download(self, name):
        host = np.empty(self.n, dtype=np.float64)
        self.runtime._copy(host, self.buffers[name])
        return host

    def stats(self, value, other="zeros"):
        r, d = self.runtime, self.buffers
        r._call("partial_stats", self.global_size, np.int32(self.n), d[value], d[other],
                d["invalid"], d["partial"], local=(256,))
        r._call("finish_stats", 1, np.int32(self.groups), d["partial"], d["stats"])
        result = np.empty(6, dtype=np.float64)
        r._copy(result, d["stats"])
        return result


class OpenCLGoldakHistory(GoldakHistory):


    def __init__(self, profile, passes, substrate_z, *, runtime=None, enable_viz=False,
                 viz_max_payload_bytes=None):
        super().__init__(profile, passes, substrate_z, enable_viz=enable_viz,
                         viz_max_payload_bytes=viz_max_payload_bytes)
        self.runtime = runtime if runtime is not None else OpenCLRuntime()
        self._device_grid = None
        self._device_state = None

    def clone(self):
        obj = super().clone()
        obj._device_state = None
        return obj

    def _upload(self):
        if self._device_grid is None:
            self._device_grid = _DeviceGrid.create(self)
        if self._device_state is None:
            self._device_state = _DeviceState(self)
        self._device_state.upload(self)

    def _resident_rates(self):
        r, d, g = self.runtime, self._device_state.buffers, self._device_grid.buffers
        m, settings = self.material, self.settings
        r._call("material_field", self.size, np.int32(self.size), d["u"],
                g["knots"], g["integrals"], g["capacities"], g["slopes"],
                np.int32(len(m.knots)), np.float64(m.offset), g["temperatures"], g["conductivities"],
                np.int32(len(m.temperatures)), d["temperature"], d["k"], d["invalid"])
        r._call("face_rates", len(self.ei), np.int32(len(self.ei)), g["ei"], g["ej"], g["areas"],
                g["thickness_i"], g["thickness_j"], d["active"], d["temperature"], d["k"],
                d["conductance"], d["flux"])
        r._call("cell_rates", self.size, np.int32(self.size), g["neighbors"], d["conductance"], d["flux"],
                d["temperature"], d["exposed"], g["contact_area"], g["volume"],
                np.float64(self.profile.ambient_c), np.float64(settings.convection_w_m2_k),
                np.float64(settings.emissivity), np.float64(settings.bottom_contact_w_m2_k),
                np.float64(m.minimum_capacity), d["power"], d["losses"], d["rate"])
        stats = self._device_state.stats("rate", "losses")
        if stats[5]:
            raise ValueError("Goldak energy outside supplied material properties; refine inputs/model")
        stable = 0.7 / max(float(stats[1]), 1e-12)
        return min(stable, settings.max_step_s), float(stats[4])

    def _rates(self):
        self._upload()
        stable, _ = self._resident_rates()
        s = self._device_state
        return s.download("temperature"), s.download("power"), s.download("losses"), stable

    def _resident_source(self, centre, direction):
        direction = np.asarray(direction, dtype=float)[:2]
        if not np.isfinite(direction).all() or np.linalg.norm(direction) < 1e-12:
            raise ValueError("Goldak source needs a nonzero planar travel direction")
        direction = direction / np.linalg.norm(direction)
        r, d, grid = self.runtime, self._device_state.buffers, self._device_grid.buffers
        g, p = self.settings, self.profile
        values = (*np.asarray(centre, dtype=float), *direction, g.lateral_mm, g.depth_mm,
                  g.front_mm, g.rear_mm, g.front_fraction, p.net_power_w, math.pi**1.5)
        r._call("source_field", self.size, np.int32(self.size), grid["points"], grid["volume"],
                d["active"], *(np.float64(value) for value in values), d["source"], d["density"])
        raw = self._device_state.stats("source", "density")
        capture = float(raw[2]) / p.net_power_w
        if not 0.05 <= capture <= 2:
            raise ValueError("Goldak source is poorly resolved or outside active material; refine geometry/source")
        r._call("normalize_source", self.size, np.int32(self.size), np.float64(capture), grid["volume"],
                d["source"], d["density"])
        normalized = self._device_state.stats("source", "density")
        return capture, float(normalized[3]), float(normalized[2])

    def _source(self, centre, direction):
        self._upload()
        capture, _, _ = self._resident_source(centre, direction)
        return self._device_state.download("source"), capture

    def _update(self, dt):
        r, d, g = self.runtime, self._device_state.buffers, self._device_grid.buffers
        m = self.material
        r._call("update_field", self.size, np.int32(self.size), np.float64(dt), d["u"], d["power"],
                d["losses"], d["source"], g["volume"], g["knots"], g["integrals"], g["capacities"],
                g["slopes"], np.int32(len(m.knots)), np.float64(m.offset), d["temperature"], d["invalid"])
        result = self._device_state.stats("temperature")
        if result[5]:
            raise ValueError("Goldak energy outside supplied material properties; refine inputs/model")
        if result[0] < self.profile.ambient_c - 1e-6:
            raise ValueError("Goldak numerical undershoot; refine the time step")
        return float(result[1])

    def advance(self, target_s, segment=None):


        if not math.isfinite(target_s) or not 0 <= target_s <= 86400:
            raise ValueError("Goldak target time must be within the 24-hour study domain")
        if target_s < self.time_s - 1e-7:
            raise ValueError("Goldak history cannot run backward")
        if segment is None and not self.has_heat():
            self.time_s = target_s
            return
        if self.time_s >= target_s - 1e-10:
            self.time_s = target_s
            return
        start = self.time_s
        try:
            self._upload()
        except self.runtime.cl.Error as exc:


            raise OpenCLRuntimeError(f"OpenCL thermal upload failed: {exc}") from exc
        try:
            while self.time_s < target_s - 1e-10:
                self.work.charge(self.size)
                stable, loss_sum = self._resident_rates()
                dt = min(stable, target_s - self.time_s)
                capture, source_sum = None, 0.0
                if segment is not None:
                    a, b = segment
                    displacement = b - a
                    distance = np.linalg.norm(displacement)
                    if distance == 0:
                        raise ValueError("Goldak source segment must have non-zero length")
                    direction = displacement / distance
                    axis_spacing = np.min([
                        np.diff(edge).min() / abs(d) for edge, d in zip(self.edges, abs(direction))
                        if d > 1e-12
                    ])
                    dt = min(dt, axis_spacing / 2 / distance * (target_s - start))
                    for _ in range(20):
                        f = (self.time_s + dt / 2 - start) / (target_s - start)
                        capture, max_density, source_sum = self._resident_source(a + (b - a) * f, b - a)
                        limit = 20 * self.material.minimum_capacity / max_density
                        if dt <= limit:
                            break
                        dt = 0.9 * limit
                    else:
                        raise ValueError("Goldak source timestep could not be resolved")
                else:
                    self.runtime.cl.enqueue_copy(self.runtime.queue, self._device_state.buffers["source"],
                                                 self._device_state.buffers["zeros"], byte_count=8 * self.size)
                if dt < 1e-8:
                    raise ValueError("Goldak timestep is too small for the bounded preview")
                self.peak_c = max(self.peak_c, self._update(dt))
                self.input_j += source_sum * dt
                self.loss_j += loss_sum * dt
                if capture is not None:
                    self.capture_min = min(self.capture_min, capture)
                    self.capture_max = max(self.capture_max, capture)
                self.time_s += dt
                if self._viz_enabled and self._viz_unavailable_reason is None:
                    self._record_viz_snapshot(self._device_state.download("temperature"))
                self.steps += 1
            self.time_s = target_s
        except self.runtime.cl.Error as exc:
            raise OpenCLRuntimeError(f"OpenCL thermal execution failed: {exc}") from exc
        finally:


            pending_error = sys.exc_info()[1]
            try:
                np.copyto(self.u, self._device_state.download("u"))
            except Exception as recovery_error:
                if pending_error is None:
                    if isinstance(recovery_error, self.runtime.cl.Error):
                        raise OpenCLRuntimeError(
                            f"OpenCL thermal state recovery failed: {recovery_error}") from recovery_error
                    raise


                add_note = getattr(pending_error, "add_note", None)
                if add_note is not None:
                    add_note(f"GPU state recovery also failed: {recovery_error}")
