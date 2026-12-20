# BD.Cortech training

Where each piece runs:

| Step | Runs on | Why |
|---|---|---|
| Classification, migration, pair generation, dataset export, trigger check | Oracle VM (1 GB) or any box with the BD .env | Plain Python and Supabase calls; no model |
| Fine-tuning (train_bd_cortech.py) | Rented GPU, 24 GB+ VRAM, deleted after each run | Unsloth bf16 LoRA on Qwen 3.5 4B (2B fallback) |
| Eval gate (eval_gate.py) | GPU instance or laptop | Pure Python on saved outputs |
| Serving (Ollama, deploy_bd_cortech.sh) | Machine with 8 GB+ RAM that stays on | Q4_K_M 4B GGUF needs about 3 to 4 GB RAM; the 1 GB VMs cannot host it |

The app calls the model through utils/llm.complete when LLM_PROVIDER=bd_cortech
(or auto with a healthy endpoint) for the stages in BD_CORTECH_STAGES. If the
endpoint fails, it falls back to Claude (BD_CORTECH_FALLBACK=hosted).

Cycle: new proposal -> cortech_documents (trigger) -> learning_events ->
scripts/bd_cortech_learning_loop.py process-events -> training_pairs ->
export (dataset version) -> check-trigger (150 new pairs, 5 new wins, or 90 days
with 20+ new pairs; never below 500 train pairs) -> GPU run -> eval gate ->
register -> deploy_bd_cortech.sh -> promote. Rollback: deploy_bd_cortech.sh --rollback <version>
then learning_loop rollback.

Nothing here rents a GPU or spends money on its own; the GPU steps are printed
for a person to run.
