"""Small shot orchestrator over the ORIGINAL Continuum reference-context primitives.

Managed temporary buffers only; no Resume, Review or persistent generation cache.
"""
from __future__ import annotations
import json
import logging
from contextlib import ExitStack, nullcontext
from functools import partial, wraps
from . import storage
from .version import __version__
from .vendor.continuum import storage_settings
from pathlib import Path
import torch
from .plan import (normalize_plan, shot_geometry, execution_plan, compile_part_prompt, effective_references, asset_path,
                   FPS, PlanError, DEFAULT_WIDTH, DEFAULT_HEIGHT, validate_dimension, studio_resolution, used_asset_ids)
from .media import load_image, render_original_audio, resolve_resolution
from .vendor.continuum.constants import V2_CONTINUITY_AUTO
from .vendor.continuum.temporal import make_extension_shape, largest_context_capacity
from .vendor.continuum.state import (capture_state, select_context, context_fingerprint, assert_context_unchanged)
from .vendor.continuum.continuation import prepare_conditioning, POLICY_REPLACE
from .vendor.continuum.model_patch import clone_model_for_chunk, LayoutValidationProfiler
from .continuity_audit import get_audit_mode, inspect_context, build_audit_record
from .vendor.continuum.reference import (prepare_reference_assets, encode_reference_latents,
                                        encode_reference_prompt, ReferenceImageBundle)
from .vendor.continuum.driving_audio import (prepare_driving_audio_source, encode_driving_audio,
                                           slice_driving_audio_latent, attach_driving_audio)
from .vendor.continuum.v2.h3_builder import (prepare_identity_assets, encode_prompt_conditioning,
                                          attach_keyframes, empty_h3_latent)
from .vendor.continuum.v2.sampling import sample_chunk, latent_to_cpu, latent_from_cpu
from .vendor.continuum.v2.motion import choose_context_frames
from .vendor.continuum.v2.seeds import derive_chunk_seed
from .vendor.continuum.decode_base import decode_video, decode_audio
from .seam import correct_boundary, correct_exposure_ramp, correct_overlap_step, correct_overlap_flash, exposure_reference, TAIL_FRAMES

LOG = logging.getLogger('h3_continuum_ez')


def _cancel():
    import comfy.model_management
    comfy.model_management.throw_exception_if_processing_interrupted()


def _memory_check(frames, width, height):
    # Estimate final float32 RGB alone, not a universal RAM guarantee.
    estimate = int(frames) * int(width) * int(height) * 3 * 4
    try:
        import psutil
    except ImportError:
        return estimate
    available = psutil.virtual_memory().available
    if estimate > available * .7:
        raise MemoryError(f'EZ output RGB requires about {estimate/2**30:.2f} GiB, before decode workspace; reduce resolution or shots (available {available/2**30:.2f} GiB)')
    return estimate


def _managed_run(function):
    @wraps(function)
    def call(**kwargs):
        manager = storage_settings.get_manager()
        try:
            with manager.operation() if manager else nullcontext():
                with ExitStack() as stack:
                    return function(**kwargs, _stack=stack)
        finally:
            # The unchanged Continuum backend only reclaims storage with no live aliases.
            try:
                storage.collect()
            except Exception:
                LOG.warning('Deferred scratch cleanup', exc_info=True)
    return call


def _sample_part(plan, g, shot_layout, *, model, clip, video_vae, audio_vae,
                 sampler, sigmas, seed, width, height, paths, external, audio_master,
                 previous, audit_mode, audit_records, emit, event, variation=0):
    """Prepare and sample one part, then hand only CPU latents to the decoder."""
    part_number = g['index'] + 1
    context_frames, score, reason = 0, 0., 'scene start'
    if previous is not None:
        context_frames, score, reason = choose_context_frames(V2_CONTINUITY_AUTO, previous)
        shape = make_extension_shape(context_frames, g['seconds'])
        physical = shape.total_frames
        if shape.net_new_frames != g['frames']: raise RuntimeError('Planner/core frame disagreement')
    else:
        physical = g['frames']
    shot = plan['shots'][g['shot_index']]
    # At most the current part's sources/conditioning exist. Pillow shrinks
    # before float32 conversion; no all-shot image or conditioning cache.
    refs = effective_references(plan, shot)
    image_ids = {plan['reference_slots'][r-1] for r in refs}
    image_ids.update(x for x in (g['first_image'],g['last_image']) if x)
    images = {aid:load_image(paths[aid], (width,height)) for aid in image_ids}
    identity = prepare_identity_assets(video_vae,width=width,height=height,
        first_frame=images.get(g['first_image']),last_frame=images.get(g['last_image']))
    padded = [images[plan['reference_slots'][r-1]] for r in refs]+[None]*(9-len(refs))
    ra = prepare_reference_assets(reference_image_1=padded[0],reference_image_2=padded[1],
        reference_image_3=padded[2],image_references=ReferenceImageBundle(tuple(padded[3:])),
        output_width=width,output_height=height,size_mode='Match Output')
    ra = encode_reference_latents(video_vae, ra) if ra else None
    text, picture_map = compile_part_prompt(plan, g, external, geometry=shot_layout)
    if ra:
        base = encode_reference_prompt(clip,text,ra,first_image=identity.first_image,last_image=identity.last_image)
    else:
        base = encode_prompt_conditioning(clip,text,first_image=identity.first_image,last_image=identity.last_image)
    latent = empty_h3_latent(width, height, physical)
    conditioning = attach_keyframes(base, frame_count=physical, first_latent=identity.first_latent, last_latent=identity.last_latent)
    protected = None
    audit_context = None
    if previous is not None:
        vc, ac, phase = select_context(previous, context_frames, include_audio=True)
        protected = (vc, ac, context_fingerprint(vc, ac))
        conditioning = prepare_conditioning(conditioning, video_context=vc, audio_context=ac,
                     audio_grid_offset=phase, context_frames=context_frames, new_frame_count=physical,
                     first_frame_policy=POLICY_REPLACE, preserve_last_frame=g['last_image'] is not None)
    guide = None
    if audio_master is not None:
        rate = int(audio_master['sample_rate'])
        start = round((g['start_frame']-context_frames)*rate/FPS)
        count = round(physical*rate/FPS)
        window = audio_master['waveform'][...,start:start+count]
        if window.shape[-1]<count: window=torch.nn.functional.pad(window,(0,count-window.shape[-1]))
        source=prepare_driving_audio_source({'waveform':window,'sample_rate':rate},audio_vae,target_frames=physical,fps=FPS)
        audio_assets=encode_driving_audio(source,audio_vae)
        guide=slice_driving_audio_latent(audio_assets,cumulative_retained_before=0,total_frames=physical,trim_frames=0,fps=FPS)
        del window,source,audio_assets
    conditioning = attach_driving_audio(conditioning, guide)
    if audit_mode != 'off' and protected is not None:
        try:
            audit_context = inspect_context(
                conditioning, video_context=vc, audio_context=ac,
                context_frames=context_frames, audio_grid_offset=phase,
            )
        except Exception as exc:
            # Diagnostics must not stop report mode or expose input contents.
            audit_context = {'metadata_ok': False, 'metadata_errors': [
                'context inspection failed: ' + type(exc).__name__]}
    audit_profiler = (
        LayoutValidationProfiler(route_markers='h3ez-reference_context_v1')
        if audit_mode != 'off' and protected is not None else None
    )
    chunk_model = clone_model_for_chunk(model, strict=False, debug=False, chunk_index=part_number,
                                        context_frames=context_frames or None,
                                        validation_profiler=audit_profiler)
    shot_seed = derive_chunk_seed(seed, g['shot_index'], 0)
    actual_seed = shot_seed if g['part_index']==0 else derive_chunk_seed(shot_seed,g['part_index'],0)
    if variation:
        actual_seed = derive_chunk_seed(actual_seed, g['index'], variation)
    LOG.info('EZ Shot %d/%d part %d/%d: %.3fs seed=%s context=%df (%s)',
             g['shot_index']+1,len(plan['shots']),g['part_index']+1,g['part_count'],
             g['seconds'],actual_seed,context_frames,reason)
    emit('sampling', **event)
    sampled = sample_chunk(model=chunk_model, conditioning=conditioning, latent=latent,
                           sampler=sampler, sigmas=sigmas, seed=actual_seed, enable_preview=True)
    if protected: assert_context_unchanged(*protected)
    if audit_mode != 'off':
        proof = build_audit_record(
            part=part_number, shot=g['shot_index']+1, transition=g['transition'],
            context_frames=context_frames, motion_score=score,
            selection_reason=reason, context=audit_context, profiler=audit_profiler,
        )
        audit_records.append(proof)
        if not proof['ok']:
            LOG.warning('H3EZ_CONTINUITY_AUDIT %s', json.dumps(proof, sort_keys=True, allow_nan=False))
            if audit_mode == 'assert':
                raise RuntimeError('H3EZ continuity audit failed; inspect continuation evidence in server log')
    video, audio = latent_to_cpu(sampled)
    stored = latent_from_cpu(video, audio)
    next_state = capture_state(stored, source_frame_count=physical, clip_index=part_number,
                               capacity_frames=largest_context_capacity(g['frames']))
    record = {'shot': g['shot_index']+1, 'seed': actual_seed, 'context_frames': context_frames,
              'physical_frames': physical, **g, 'picture_map': picture_map}
    return stored, next_state, record


def _decode_part(video_vae, latent, *, width, height, record, previous_tail, refine_exposure=False):
    """Trim the reproduced context and apply the existing seam correction."""
    physical = record['physical_frames']
    trim = record['context_frames']
    raw = decode_video(video_vae, latent)
    if raw.shape[0] < physical: raise RuntimeError('Video VAE returned fewer frames than requested')
    if raw.shape[1:3] != (height, width): raise RuntimeError('Video VAE changed output geometry')
    if not bool(torch.isfinite(raw).all()): raise RuntimeError('Decoded video contains NaN/Inf')
    part = raw[trim:physical]
    if part.shape[0] != record['frames']: raise RuntimeError('Decoded video count mismatch')
    if previous_tail is not None:
        _cancel()
        tail, exposure = previous_tail
        prefix, seam = correct_boundary(tail, part)
        if prefix is None and exposure is not None:
            overlap = raw[max(0, trim - 2):trim]
            patch, diagnosis = correct_exposure_ramp(exposure, part, overlap)
            if patch is None:
                patch, diagnosis = correct_overlap_step(tail, part, overlap)
            if patch is None:
                patch, diagnosis = correct_overlap_flash(tail, part, overlap)
            if patch is not None:
                prefix, seam = patch, diagnosis
        if prefix is not None:
            part[:prefix.shape[0]].copy_(prefix)
        record['seam'] = seam
        LOG.info('EZ boundary part %d: %s', record['index']+1, seam)
        del prefix
    # A clone is essential: a view would pin the entire decoded chunk in RAM.
    analysis = exposure_reference(part) if refine_exposure else None
    return part, (part[-TAIL_FRAMES:].clone().contiguous(), analysis)


def _restore_audio_tail(previous, overlap, rate):
    """Replace a collapsed decoder edge only when the same-time context has sound."""
    probe = max(1, round(rate * .005))
    count = 6 * probe
    if min(previous.shape[-1], overlap.shape[-1]) < count:
        return
    tail, source = previous[..., -count:], overlap[..., -count:]
    def rms(wave):
        return float(wave.float().square().mean().sqrt())
    level = rms(tail[..., :2*probe])
    if level < .001 or rms(tail[..., -probe:]) > .05*level or rms(source[..., -probe:]) < .2*level:
        return
    # Crossfade before the dropout; copy the final 15 ms from the incoming
    # decoder so its last sample is contiguous with the first retained sample.
    fade = count // 2
    weight = torch.linspace(0, 1, fade, dtype=tail.dtype, device=tail.device)
    tail[..., :fade].lerp_(source[..., :fade], weight)
    tail[..., fade:].copy_(source[..., fade:])


def _audio_window(audio_vae, latent, record, master, previous_audio=None):
    start_frame, frames = record['start_frame'], record['frames']
    if master is not None:
        rate = master['sample_rate']
        start = round(start_frame * rate / FPS)
        stop = round((start_frame + frames) * rate / FPS)
        return rate, master['waveform'][..., start:stop]
    decoded = decode_audio(audio_vae, latent)
    rate, wav = decoded['sample_rate'], decoded['waveform']
    if not bool(torch.isfinite(wav).all()):
        raise RuntimeError('Decoded audio contains NaN/Inf')
    wanted = round((start_frame + frames) * rate / FPS) - round(start_frame * rate / FPS)
    source_start = round(record['context_frames'] * rate / FPS)
    wave_part = wav[..., source_start:source_start + wanted]
    missing = wanted - wave_part.shape[-1]
    if missing > math_ceil_sample_tick(rate):
        raise RuntimeError('Decoded audio is shorter than its H3 frame grid allows')
    if source_start and previous_audio is not None and previous_audio[0] == rate:
        _restore_audio_tail(previous_audio[1], wav[..., :source_start], rate)
    return rate, torch.nn.functional.pad(wave_part, (0, missing)) if missing else wave_part


def _review_proxy(run, images, rate, wave, *, before=(), start=0, end=None, boundary=None):
    from itertools import chain
    from .preview_session import PreviewSession
    from .stream_video import StreamVideo

    small = PreviewSession._small
    height, width = small(images[0]).shape[:2]
    subfolder = f'h3_continuum_ez/runs/{run.run}/previews'
    output_root = run.folder.parents[2]
    with StreamVideo(output_root, width, height, FPS, _cancel, subfolder=subfolder,
                     preset='ultrafast', crf='28') as writer:
        writer.configure_audio(rate, wave.shape[1])
        writer.append(chain(before, (small(frame) for frame in images)))
        info = writer.finish({'waveform': wave, 'sample_rate': rate}, len(before) + len(images))
    return {**info, 'start': start, 'end': end, 'boundary': boundary}


def _review_candidate(run, parts, geometry, sample, master, video_decoder, audio_vae, width, height, emit):
    """Generate or recover the current candidate while rereading only its accepted parent."""
    from .preview_session import PreviewSession

    index = len(run.state['accepted'])
    g = parts[index]
    accepted = run.state['accepted']
    pending = run.state['pending']
    raw = pending['raw']
    previous_raw = accepted[-1] if accepted else None
    previous = None
    previous_latent = None
    event = dict(shot_id=g['shot_id'], part_index=g['part_index'], part_count=g['part_count'])
    if previous_raw:
        previous_latent = run.load_raw(previous_raw)
    if raw is None:
        if previous_latent is not None and g['transition'] != 'cut':
            parent = previous_raw['record']
            previous = capture_state(previous_latent, source_frame_count=parent['physical_frames'],
                                     clip_index=index, capacity_frames=largest_context_capacity(parent['frames']))
        emit('preparing', **event)
        latent, _, record = sample(g, geometry[g['shot_index']], previous=previous, event=event,
                                    variation=run.state['variation'])
        raw = run.save_raw(latent, record)
    else:
        latent = run.load_raw(raw)
    _cancel()
    emit('decoding', **event)
    tail, left, left_wave, left_rate = None, None, None, None
    if previous_latent is not None:
        parent = dict(previous_raw['record'])
        prior_tail = None
        if parent['transition'] != 'cut' and len(accepted) > 1:
            earlier = accepted[-2]
            prior_frames, prior_tail = _decode_part(video_decoder, run.load_raw(earlier), width=width, height=height,
                                                    record=dict(earlier['record']), previous_tail=None)
            del prior_frames
        previous_frames, tail = _decode_part(video_decoder, previous_latent, width=width, height=height,
                                             record=parent, previous_tail=prior_tail)
        left = [PreviewSession._small(frame).clone() for frame in previous_frames[-48:]]
        del previous_frames
        left_rate, wave = _audio_window(audio_vae, previous_latent, parent, master)
        stop = parent['start_frame'] + parent['frames']
        count = round(stop * left_rate / FPS) - round((stop - len(left)) * left_rate / FPS)
        left_wave = wave[..., -count:].clone()
        del wave, previous_latent
    record = dict(raw['record'])
    images, _ = _decode_part(video_decoder, latent, width=width, height=height, record=record,
                             previous_tail=tail if g['transition'] != 'cut' else None)
    previous_audio = (left_rate, left_wave) if left_wave is not None and g['transition'] != 'cut' else None
    rate, wave = _audio_window(audio_vae, latent, record, master, previous_audio)
    preview = _review_proxy(run, images, rate, wave, start=g['start'], end=g['end'])
    join = None
    if left is not None and left_rate == rate:
        right_frames = min(len(images), 72)
        count = round((g['start_frame'] + right_frames) * rate / FPS) - round(g['start_frame'] * rate / FPS)
        join = _review_proxy(run, images[:right_frames], rate, torch.cat((left_wave, wave[..., :count]), dim=-1), before=left,
                             boundary=len(left) / FPS)
    run.ready({**raw, 'record': record}, preview, join)
    emit('part_complete', **event, clip=preview)


@_managed_run
@torch.inference_mode()
def run_engine(*, model, clip, video_vae, audio_vae, sampler, sigmas,
               timeline: dict, seed: int, input_root: Path, width: int | None = None,
               height: int | None = None, megapixels: float | None = None, aspect: str | None = None,
               buffer_backend='RAM', output_mode='Images', output_root=None, video_result=None,
               progress=None, preview_session=None, review=None, video_decode_vae=None, _stack=None):
    from comfy import model_base

    video_decoder = video_vae if video_decode_vae is None else video_decode_vae
    music_model_type = getattr(model_base, 'MiniMaxMusic3', None)
    if music_model_type is not None and isinstance(getattr(model, 'model', None), music_model_type):
        raise PlanError('MODEL is MiniMax Music3. Select a MiniMax H3 video model in the upstream loader.')
    if output_mode not in ('Images', 'Long video'):
        raise PlanError('Unknown output mode')
    streaming = output_mode == 'Long video'
    if streaming and (output_root is None or video_result is None):
        raise PlanError('Long video requires an output directory and result receiver')
    plan = normalize_plan(timeline['plan'])
    from .enhancer import verified_plan
    if plan.get('resolution', {}).get('source') == 'studio':
        width, height = studio_resolution(plan['resolution'])
    legacy_size = width is None and height is None and (megapixels is not None or aspect is not None)
    if not legacy_size:
        width = DEFAULT_WIDTH if width is None else width
        height = DEFAULT_HEIGHT if height is None else height
        validate_dimension(width, 'Width')
        validate_dimension(height, 'Height')
    external = timeline.get('external_prompt')
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**64:
        raise PlanError('Seed must be uint64')
    if not torch.is_tensor(sigmas) or sigmas.ndim != 1 or sigmas.numel() < 2 or not bool(torch.isfinite(sigmas).all()):
        raise PlanError('SIGMAS must be a finite 1D schedule')
    if not bool((sigmas[:-1] >= sigmas[1:]).all()) or float(sigmas[-1]) != 0:
        raise PlanError('EZ requires a descending full-denoise SIGMAS schedule ending at zero')
    if audio_vae is None: raise PlanError('Connect the H3 Audio VAE')
    geometry = shot_geometry(plan)
    parts = execution_plan(plan, geometry=geometry)
    audit_mode = get_audit_mode()
    audit_records = []
    emit = progress or (lambda *a, **kw: None)
    total_frames = sum(g['frames'] for g in geometry)
    by_id = {a['id']: a for a in plan['assets']}
    # Validate every referenced input before expensive model work.
    used = used_asset_ids(plan, parts=parts)
    paths = {aid: asset_path(asset, input_root) for aid, asset in by_id.items() if aid in used}
    if legacy_size:
        first = parts[0]['first_image']
        width, height = resolve_resolution(
            .3 if megapixels is None else megapixels,
            '16:9' if aspect is None else aspect,
            load_image(paths[first], (2048,2048)) if first else None,
        )
    plan, assist_warnings = verified_plan(plan, input_root)
    for warning in assist_warnings: LOG.warning('Prompt enhancer: %s', warning)
    review_store = None
    if review:
        from .review_contract import run_identity

        review_store, command, source_graph = review
        identity = run_identity(timeline, input_root, width, height, sigmas, output_mode, source_graph)
        operation = review_store.begin(command, identity, len(parts), seed)
        if operation is None:
            return None
        if operation != 'export':
            emit('start', parts=parts)
            master = render_original_audio(plan, input_root, total_frames, stack=_stack, cancel=_cancel)
            sample = partial(_sample_part, plan, model=model, clip=clip, video_vae=video_vae, audio_vae=audio_vae,
                             sampler=sampler, sigmas=sigmas, seed=seed, width=width, height=height, paths=paths,
                             external=external, audio_master=master, audit_mode=audit_mode,
                             audit_records=audit_records, emit=emit)
            _review_candidate(review_store, parts, geometry, sample, master, video_decoder, audio_vae, width, height, emit)
            return None
    estimate = total_frames * width * height * 3 * 4
    if streaming:
        # Only the largest working chunk needs decoding; no full-length IMAGE buffer.
        backend = storage.select_backend('Disk-backed', max(g['frames']+39 for g in parts)*width*height*12)
    elif buffer_backend == 'RAM':
        _memory_check(total_frames, width, height)
        backend = 'RAM'
    else:
        backend = storage.select_backend(buffer_backend, estimate)
    writer = None
    if streaming:
        from .stream_video import StreamVideo
        writer = _stack.enter_context(StreamVideo(output_root, width, height, FPS, _cancel))
    emit('start', parts=parts)
    audio_master = render_original_audio(plan, input_root, total_frames, stack=_stack, cancel=_cancel)
    previous, records, previous_tail = None, [], None
    frames_out, generated_audio, audio_rate = None, None, None
    image_allocation = audio_allocation = None
    for g in parts:
        _cancel()
        event = dict(shot_id=g['shot_id'],part_index=g['part_index'],part_count=g['part_count'])
        emit('preparing', **event)
        if g['transition'] == 'cut':
            previous = previous_tail = None
        shot_layout = geometry[g['shot_index']]
        if review_store:
            raw = review_store.state['accepted'][g['index']]
            latent = review_store.load_raw(raw)
            record = dict(raw['record'])
        else:
            latent, previous, record = _sample_part(
                plan, g, shot_layout, model=model, clip=clip,
                video_vae=video_vae, audio_vae=audio_vae, sampler=sampler, sigmas=sigmas,
                seed=seed, width=width, height=height, paths=paths, external=external,
                audio_master=audio_master, previous=previous, audit_mode=audit_mode,
                audit_records=audit_records, emit=emit, event=event,
            )
        records.append(record)
        _cancel()
        emit('decoding', **event)
        part, previous_tail = _decode_part(
            video_decoder, latent, width=width, height=height, record=record, previous_tail=previous_tail,
            # Saved reviews retain their original preview and export treatment.
            refine_exposure=review_store is None,
        )
        if not streaming:
            if frames_out is None:
                shape = (total_frames, *part.shape[1:])
                if backend == 'Disk-backed':
                    image_allocation = storage.allocate(_stack, shape, part.dtype)
                    frames_out = image_allocation.tensor
                else:
                    frames_out = torch.empty(shape, dtype=part.dtype, device='cpu')
            frames_out[g['start_frame']:g['start_frame']+g['frames']].copy_(part)
        # Imported audio is authoritative: do not decode/normalize discarded model audio.
        if audio_master is None:
            previous_audio = None
            if generated_audio is not None and g['transition'] != 'cut':
                previous_start = round(parts[g['index']-1]['start_frame'] * audio_rate / FPS)
                previous_stop = round(g['start_frame'] * audio_rate / FPS)
                previous_audio = (audio_rate, generated_audio[..., previous_start:previous_stop])
            rate, wave_part = _audio_window(audio_vae, latent, record, None, previous_audio)
            if audio_rate is None:
                audio_rate = rate
                shape = (1, wave_part.shape[1], round(total_frames*rate/FPS))
                if backend == 'Disk-backed':
                    audio_allocation = storage.allocate(_stack, shape, wave_part.dtype)
                    generated_audio = audio_allocation.tensor
                else:
                    generated_audio = torch.empty(shape, dtype=wave_part.dtype)
            elif audio_rate != rate: raise RuntimeError('Audio sample rate changed between shots')
            start = round(g['start_frame']*rate/FPS)
            stop = round((g['start_frame']+g['frames'])*rate/FPS)
            generated_audio[..., start:stop].copy_(wave_part)
        track = audio_master if audio_master is not None else {'sample_rate':audio_rate, 'waveform':generated_audio}
        if writer:
            writer.configure_audio(int(track['sample_rate']), int(track['waveform'].shape[1]))
            writer.append(part)
        preview = {}
        if preview_session is not None:
            rate = track['sample_rate']
            segment_audio={'sample_rate':rate,'waveform':track['waveform'][...,round(g['start_frame']*rate/FPS):round((g['start_frame']+g['frames'])*rate/FPS)]}
            preview=preview_session.append(part,segment_audio,g,shot_layout,_cancel)
            del segment_audio
        emit('part_complete', **event, **preview)
        del part, latent
        if audio_master is None:
            del wave_part
        if backend == 'Disk-backed':
            storage.collect()
    previous = previous_tail = None
    if image_allocation:
        frames_out = image_allocation.publish()
    if audio_allocation:
        generated_audio = audio_allocation.publish()
    final_audio = audio_master if audio_master is not None else {'waveform': generated_audio, 'sample_rate': audio_rate}
    if writer:
        video_result.update(writer.finish(final_audio, total_frames))
    report = '\n'.join([
        f'H3 Continuum EZ Studio {__version__} — original reference_context_v1',
        f'Prompt enhancer: {"ON" if plan.get("prompt_enhancer",{}).get("enabled") else "OFF"}; no AI inference during video generation.',
        *assist_warnings,
        f'{width}x{height}, {total_frames} frames at 24 fps, {total_frames/FPS:.3f}s',
        f'Audio: {"original edited source; no generated audio mixed" if audio_master is not None else "H3 generated"}',
        f'Output: {output_mode}; backend: {backend}; full RGB size: {estimate/2**30:.2f} GiB ({"not allocated" if streaming else "logical size"}). Original Continuum seed derivation retained.',
        *[f"Shot {r['shot']} part {r['part_index']+1}/{r['part_count']}: {r['seconds']:.3f}s, context {r['context_frames']}f, seed {r['seed']}, {r['picture_map']}"
          + (f"; boundary {r['seam']['method']}, peak {r['seam'].get('peak_before',0):.5f} -> {r['seam'].get('peak_after',0):.5f}" if 'seam' in r else '')
          for r in records],
        *('H3EZ_CONTINUITY_AUDIT ' + json.dumps(audit, sort_keys=True, allow_nan=False)
          for audit in audit_records),
    ])
    return frames_out, final_audio, float(FPS), report


def math_ceil_sample_tick(rate):
    import math
    return math.ceil(rate / 40) + 2
