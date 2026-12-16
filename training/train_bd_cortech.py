"""Fine-tune BD.Cortech with Unsloth. Runs ONLY on a rented GPU (24 GB+ VRAM).

    python training/train_bd_cortech.py --dataset artifacts/bd_cortech_datasets/v0001 \
        --base-model unsloth/Qwen3.5-4B --run-id <uuid> --out runs/<uuid>

Writes to --out:
    adapter/                    LoRA adapter (keep; small)
    bd-cortech-Q4_K_M.gguf      quantised model for Ollama
    eval_outputs.jsonl          candidate answers on the eval split
    baseline_outputs.jsonl      base-model answers on the same prompts
    train_metrics.json

bf16 LoRA (not 4-bit QLoRA): Unsloth advises against QLoRA for Qwen 3.5.
Use --base-model unsloth/Qwen3.5-2B if the 4B run does not fit or fails the gate.
"""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def weighted_examples(rows: list[dict], seed: int = 17) -> list[dict]:
    """Repeat won examples, keep others once; weight 0 is already dropped at export."""
    rng = random.Random(seed)
    out = []
    for row in rows:
        weight = float(row.get("meta", {}).get("weight", 1.0))
        copies = 2 if weight >= 1.0 else 1
        out.extend([{"messages": row["messages"]}] * copies)
    rng.shuffle(out)
    return out


def generate(model, tokenizer, rows: list[dict], max_new_tokens: int) -> list[dict]:
    out = []
    for row in rows:
        prompt_msgs = row["messages"][:-1]
        text = tokenizer.apply_chat_template(prompt_msgs, tokenize=False, add_generation_prompt=True,
                                             enable_thinking=False)
        inputs = tokenizer(text, return_tensors="pt").to(model.device)
        ids = model.generate(**inputs, max_new_tokens=max_new_tokens, temperature=0.6, top_p=0.9, do_sample=True)
        answer = tokenizer.decode(ids[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
        out.append({"prompt": prompt_msgs, "reference": row["messages"][-1]["content"],
                    "output": answer, "meta": row.get("meta", {})})
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--base-model", default="unsloth/Qwen3.5-4B")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-seq-length", type=int, default=8192)
    parser.add_argument("--epochs", type=float, default=2.0)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--rank", type=int, default=32)
    parser.add_argument("--eval-limit", type=int, default=60)
    parser.add_argument("--quant", default="q4_k_m")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    # Heavy imports only on the GPU box.
    from unsloth import FastLanguageModel
    from unsloth.chat_templates import train_on_responses_only
    from datasets import Dataset
    from trl import SFTConfig, SFTTrainer

    train_rows = load_jsonl(args.dataset / "train.jsonl")
    eval_rows = load_jsonl(args.dataset / "eval.jsonl")[: args.eval_limit]
    if len(train_rows) < 200:
        raise SystemExit(f"only {len(train_rows)} training rows; refusing to train")

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=args.base_model, max_seq_length=args.max_seq_length, load_in_4bit=False, dtype=None,
    )
    FastLanguageModel.for_inference(model)
    baseline = generate(model, tokenizer, eval_rows, max_new_tokens=1200)
    (args.out / "baseline_outputs.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in baseline) + "\n", encoding="utf-8")

    model = FastLanguageModel.get_peft_model(
        model, r=args.rank, lora_alpha=args.rank, lora_dropout=0.0, bias="none",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        use_gradient_checkpointing="unsloth", random_state=17,
    )

    def to_text(batch):
        return {"text": [tokenizer.apply_chat_template(m, tokenize=False, enable_thinking=False)
                         for m in batch["messages"]]}

    train_ds = Dataset.from_list(weighted_examples(train_rows)).map(to_text, batched=True)
    eval_ds = Dataset.from_list([{"messages": r["messages"]} for r in eval_rows]).map(to_text, batched=True)
    trainer = SFTTrainer(
        model=model, tokenizer=tokenizer, train_dataset=train_ds, eval_dataset=eval_ds,
        args=SFTConfig(
            dataset_text_field="text", max_seq_length=args.max_seq_length, per_device_train_batch_size=2,
            gradient_accumulation_steps=8, num_train_epochs=args.epochs, learning_rate=args.lr,
            lr_scheduler_type="cosine", warmup_ratio=0.05, logging_steps=10, eval_strategy="epoch",
            save_strategy="epoch", bf16=True, optim="adamw_8bit", weight_decay=0.01, seed=17,
            output_dir=str(args.out / "checkpoints"), report_to="none",
        ),
    )
    trainer = train_on_responses_only(trainer, instruction_part="<|im_start|>user\n",
                                      response_part="<|im_start|>assistant\n")
    stats = trainer.train()
    metrics = {"train_loss": stats.training_loss, **trainer.evaluate(), "train_rows": len(train_ds),
               "base_model": args.base_model, "run_id": args.run_id}
    (args.out / "train_metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")

    model.save_pretrained(str(args.out / "adapter"))
    tokenizer.save_pretrained(str(args.out / "adapter"))
    FastLanguageModel.for_inference(model)
    candidate = generate(model, tokenizer, eval_rows, max_new_tokens=1200)
    (args.out / "eval_outputs.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in candidate) + "\n", encoding="utf-8")

    model.save_pretrained_gguf(str(args.out / "gguf"), tokenizer, quantization_method=args.quant)
    produced = sorted((args.out / "gguf").glob("*.gguf"))
    if produced:
        produced[-1].rename(args.out / "bd-cortech-Q4_K_M.gguf")
    print(json.dumps(metrics, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
