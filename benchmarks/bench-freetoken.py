#!/usr/bin/env python3
"""Record matched FreeToken / llama.cpp prompt and decode benchmarks in a text log."""
import argparse
import datetime as dt
import hashlib
import json
import time
import urllib.error
import urllib.request

TUNER_PROMPT = (
    "The lighthouse keeper had kept a logbook for thirty-one years, and in all that time he had never once written down a lie. "
    "So when the ship appeared on the horizon on the first calm morning of October, with no flag, no lights and no one on deck, "
    "he sat at his small wooden table for a long while before he picked up the pen. Below him the sea was flat and grey, and the "
    "gulls had gone quiet. He wrote the date, the hour and the direction of the wind, and then he stopped, because the next line "
    "would have to say what he had seen, and he was no longer sure that he had seen it at all. This is what he finally wrote:"
)
LONG_SEED = (
    "A careful field researcher records the weather, location, time, and observations before drawing conclusions. "
    "The notebook should distinguish direct measurements from estimates, preserve the order of events, and note uncertainty. "
)


def post_json(url, body, timeout):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read())


def flush_freetoken_cache(url, timeout):
    req = urllib.request.Request(url.rstrip("/") + "/v1/cache/flush?timeout=300", data=b"", method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        result = json.loads(response.read())
    if result.get("status") != "ok":
        raise RuntimeError(f"FreeToken prefix-cache flush failed: {result}")
    return result


def flush_llama_cache(url, timeout):
    req = urllib.request.Request(url.rstrip("/") + "/slots", method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        slots = json.loads(response.read())
    if not slots:
        raise RuntimeError("llama.cpp returned no slots to flush")
    results = []
    for slot in slots:
        req = urllib.request.Request(
            url.rstrip("/") + f"/slots/{slot['id']}?action=erase", data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = json.loads(response.read())
        results.append({"id": slot["id"], "result": result})
    return {"status": "ok", "slots": results}


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def run_native(url, model, prompt, max_tokens, seed, timeout):
    body = {
        "prompt": prompt, "n_predict": max_tokens, "temperature": 0.8, "top_p": 0.95,
        "ignore_eos": True, "cache_prompt": False, "seed": seed,
    }
    start = time.perf_counter()
    data = post_json(url.rstrip("/") + "/completion", body, timeout)
    wall_ms = (time.perf_counter() - start) * 1000
    return data.get("timings", {}), data.get("tokens_evaluated"), data.get("tokens_predicted"), wall_ms


def run_freetoken(url, model, prompt, max_tokens, seed, timeout):
    body = {
        "model": model, "prompt": prompt, "max_tokens": max_tokens,
        "temperature": 0.8, "top_p": 0.95, "ignore_eos": True,
        "cache_prompt": False, "seed": seed, "stream": True,
        "stream_options": {"include_usage": True}, "timings_per_token": True,
    }
    req = urllib.request.Request(url.rstrip("/") + "/v1/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    start = time.perf_counter()
    first_event = last_event = None
    timings = {}
    usage = {}
    with urllib.request.urlopen(req, timeout=timeout) as response:
        for raw in response:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except json.JSONDecodeError:
                continue
            now = time.perf_counter()
            if event.get("choices"):
                choice = event["choices"][0]
                if choice.get("text"):
                    if first_event is None:
                        first_event = now
                    last_event = now
            if isinstance(event.get("timings"), dict):
                timings = event["timings"]
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
    end = time.perf_counter()
    timing = dict(timings)
    if first_event is not None:
        timing["stream_ttft_ms"] = (first_event - start) * 1000
        timing["stream_decode_span_ms"] = (last_event - first_event) * 1000 if last_event else 0.0
    timing["usage"] = usage
    return timing, usage.get("prompt_tokens"), usage.get("completion_tokens"), (end - start) * 1000


def add_metrics(record):
    t = record["timings"]
    p_n = t.get("prompt_n") or record.get("prompt_tokens")
    p_ms = t.get("prompt_ms")
    d_n = t.get("predicted_n") or record.get("completion_tokens")
    d_ms = t.get("predicted_ms")
    if p_ms and p_n:
        record["prefill_tps"] = round(1000 * p_n / p_ms, 2)
        record["prefill_ms"] = round(p_ms, 2)
        record["prefill_timing"] = "server"
    elif t.get("stream_ttft_ms") and p_n:
        record["prefill_tps"] = round(1000 * p_n / t["stream_ttft_ms"], 2)
        record["prefill_ms"] = round(t["stream_ttft_ms"], 2)
        record["prefill_timing"] = "TTFT estimate (includes queue/API overhead)"
    else:
        record["prefill_tps"] = None
        record["prefill_ms"] = None
        record["prefill_timing"] = "unavailable"
    if d_ms and d_n and d_n > 1:
        record["decode_tps"] = round(1000 * (d_n - 1) / d_ms, 2)
        record["decode_ms"] = round(d_ms, 2)
        record["decode_timing"] = "server"
    elif t.get("stream_decode_span_ms") and d_n and d_n > 1:
        record["decode_tps"] = round(1000 * (d_n - 1) / t["stream_decode_span_ms"], 2)
        record["decode_ms"] = round(t["stream_decode_span_ms"], 2)
        record["decode_timing"] = "stream estimate"
    else:
        record["decode_tps"] = None
        record["decode_ms"] = None
        record["decode_timing"] = "unavailable"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--backend", choices=("freetoken", "llama-cpp"), required=True)
    ap.add_argument("--url", required=True, help="Base URL, e.g. http://127.0.0.1:18010")
    ap.add_argument("--model", default="", help="Required by FreeToken's OpenAI endpoint")
    ap.add_argument("--out", default="/home/dre/benchmarks/inference-benchmarks.txt")
    ap.add_argument("--gpu-label", default="not specified", help="GPU(s) assigned to this benchmark run")
    ap.add_argument("--long-repeats", type=int, default=220, help="Repeated paragraph count for long prefill")
    ap.add_argument("--long-output", type=int, default=128, help="Generated tokens after long prompt")
    ap.add_argument("--baseline-output", type=int, default=2048, help="Output tokens for tuner-sized baseline")
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--timeout", type=int, default=14400)
    args = ap.parse_args()
    if args.backend == "freetoken" and not args.model:
        ap.error("--model is required for --backend freetoken")

    workloads = [
        ("moe-cache-tune short prompt / 2048-token generation", TUNER_PROMPT, args.baseline_output),
        (f"long prefill / {args.long_repeats} repeated paragraphs / {args.long_output}-token generation",
         (LONG_SEED * args.long_repeats).strip(), args.long_output),
    ]
    with open(args.out, "a", encoding="utf-8") as log:
        log.write("\n" + "=" * 78 + "\n")
        log.write(f"Benchmark started: {utc_now()}\nbackend={args.backend}  base_url={args.url}  model={args.model or '(native model)'}\n")
        log.write(f"gpu_allocation={args.gpu_label}  request_flags: temp=0.8 top_p=0.95, no prompt-cache reuse.\n")
        log.write(f"host={__import__('socket').gethostname()}  python={__import__('platform').python_version()}\n")
        log.flush()
        for name, prompt, output_tokens in workloads:
            log.write(f"\nWORKLOAD: {name}\nprompt_chars={len(prompt)} prompt_words={len(prompt.split())} prompt_sha256={hashlib.sha256(prompt.encode()).hexdigest()}\n")
            samples = []
            for i in range(args.repeats):
                seed = 1 + i
                cache_flush = None
                if args.backend == "freetoken":
                    cache_flush = flush_freetoken_cache(args.url, args.timeout)
                    timings, prompt_tokens, completion_tokens, wall_ms = run_freetoken(
                        args.url, args.model, prompt, output_tokens, seed, args.timeout)
                else:
                    cache_flush = flush_llama_cache(args.url, args.timeout)
                    timings, prompt_tokens, completion_tokens, wall_ms = run_native(
                        args.url, args.model, prompt, output_tokens, seed, args.timeout)
                row = {
                    "sample": i + 1, "seed": seed, "requested_output_tokens": output_tokens,
                    "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                    "wall_ms": round(wall_ms, 2), "cache_flush": cache_flush, "timings": timings,
                }
                add_metrics(row)
                samples.append(row)
                log.write(json.dumps(row, sort_keys=True) + "\n")
                log.flush()
            for label, key in (("prefill", "prefill_tps"), ("decode", "decode_tps")):
                vals = [s[key] for s in samples if s[key] is not None]
                if vals:
                    log.write(f"{label}_tps_mean={sum(vals)/len(vals):.2f} min={min(vals):.2f} max={max(vals):.2f}\n")
            log.flush()
        log.write(f"Benchmark finished: {utc_now()}\n")
        log.flush()
    print(f"Appended benchmark results to {args.out}")


if __name__ == "__main__":
    main()
