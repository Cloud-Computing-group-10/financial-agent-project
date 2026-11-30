# Reproducing the system and every experiment

Every command to rebuild the system and rerun every reported experiment, in order, with where it
runs, how long it takes, what it costs and which numbers to expect. The design is explained in
`README.md` and `docs/DESIGN_PLAN.md`; the AWS console steps in more detail in `docs/CLOUD.md`.

Each step says where it runs:

| Label | Where | What runs there |
|---|---|---|
| **[laptop]** | your computer (we used an Apple Silicon Mac) | quick check, FinanceBench PDFs, Qwen via mlx, Claude runs, grading, summary |
| **[ec2]** | the EC2 instance, in `~/financial-agent-project` | bulk pipeline, full database, Ollama run, load test, scaling, update |
| **[aws]** | the AWS web console | launching, stopping and resizing the instance |

The quick check (step 1) needs only the laptop. Everything else needs the full database on EC2.

To get only the tables from our committed result files, skip to step 9: it costs nothing.


## Overview: time and cost

| Step | Where | Time | Cost |
|---|---|---|---|
| 1. Quick check (5 companies) | laptop | 20 min | free |
| 2. Launch and prepare the instance | aws, ec2 | 30 min | – |
| 3. Bulk database (every SEC filer since 2019) | ec2 | ~9 h, unattended | ~$13 EC2 |
| 4. FinanceBench filings | laptop → ec2 database | ~40 min | – |
| 5. Answer key (optional) | ec2 | ~5 min | – |
| 6. E1 accuracy runs | laptop (+ ec2 for Ollama) | ~12 h in all, mostly Qwen | ~$5.50 API |
| 7. Grading and grader check | laptop | ~15 min | < $0.50 API |
| 8. E2-E6 retrieval, latency, load, scaling, update | ec2 / laptop | ~1 h | ~$2 EC2 |
| 9. Summary tables | laptop | seconds | – |

We spent about $19 on EC2 (c7i.8xlarge plus disk) and about $6 on the Anthropic API. Of that, $3.40
was the Opus closed-book check and $1.90 was all the Haiku runs.


## 0. Prerequisites

- **AWS account** on the *Paid plan*, with a vCPU quota of at least 32 for "Running On-Demand Standard
  instances" (`docs/CLOUD.md` section 0).
- **Anthropic API key**, needed only for the Claude runs and the grader (steps 6-7). The app and the
  quick check run on free Qwen2.5-3B in the `ollama` container.
- **An email address** for SEC's `User-Agent` header. SEC requires a contact for automated downloads.
- **On the laptop:** Docker (give Docker Desktop at least 8 GB of memory) and Python 3.12. For Qwen via
  mlx you also need an Apple Silicon Mac with at least 16 GB of memory.


## 1. Quick check on the laptop (5 companies, no cloud)

This builds a small database (3M, Coca-Cola, J&J, Caterpillar, Honeywell; their 2022-2023 10-Qs) and
answers questions with free Qwen.

**[laptop]** In the project folder, create `.env` and set `SEC_USER_AGENT` (your name and email). Set
`ANTHROPIC_API_KEY` too if you will use Claude. `.env` is ignored by git.

```bash
cp .env.example .env
```

**[laptop]** Start Postgres, Ollama, the API and the frontend. Then build the pilot database, which
downloads about 70 MB from SEC:

```bash
docker compose up -d --build
```

```bash
docker compose run --rm api python -m finqa.ingest
```

The first start also downloads Qwen2.5-3B and Qwen2.5-7B into Ollama (about 7 GB). Wait until this
log ends with `success`:

```bash
docker compose logs -f ollama-pull
```

Open http://localhost:8501 and click the first example, "How much did Caterpillar's operating profit
change year over year in Q2 2023?". Expected answer: an increase of $1.708 billion (from $1.944
billion to $3.652 billion), citing the Q2 2023 10-Q. Each answer takes 10-60 s on the CPU. The
sidebar lists the models that are ready: Qwen2.5-3B (the default), Qwen2.5-7B, and Claude Haiku 5.5
if the key is set. API docs: http://localhost:8080/docs.

**[laptop]** Python environment for the tests and experiments. The second requirements file is mlx-lm,
for Qwen on the Mac's GPU:

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-local-llm.txt
```

**[laptop]** Run the tests. There are 39; the database tests use a separate `finqa_test` database and are
skipped if Postgres is not running:

```bash
.venv/bin/python -m pytest
```

**[laptop]** Ask from the command line. Without `--llm` it uses Qwen2.5-3B in the Ollama container. The
first `qwen-3b` call downloads the mlx model (about 2 GB):

```bash
.venv/bin/python -m finqa.cli "Why did Caterpillar's sales increase in Q2 2023?"
```

```bash
.venv/bin/python -m finqa.cli "What was Caterpillar's revenue in Q2 2023?" --llm qwen-3b
```

```bash
.venv/bin/python -m finqa.cli "What was Caterpillar's revenue in Q2 2023?" --llm claude --model claude-haiku-5-5
```


## 2. Launch and prepare the EC2 instance

**[aws]** EC2 → Launch instance (`docs/CLOUD.md` section 2):
- Region `us-east-1`, image **Ubuntu 26.04 LTS** (x86_64), type **c7i.8xlarge** (32 vCPU, 64 GB, ~$1.43/h)
- Key pair `finqa` (RSA, .pem), saved as `~/.ssh/finqa.pem`
- Security group: SSH (22) and TCP 8501 from **My IP** only
- Storage: **250 GB gp3**
- Optional: IAM instance profile with S3 access, for the S3 copy in step 3

**[laptop]** Copy the project to the instance and log in. `<host>` is the instance's public DNS name:

```bash
chmod 400 ~/.ssh/finqa.pem
```

```bash
rsync -av --exclude .venv --exclude .git --exclude data/bulk --exclude data/financebench/pdfs --exclude .env --exclude eval/results/archive -e "ssh -i ~/.ssh/finqa.pem" ./ ubuntu@<host>:~/financial-agent-project/
```

```bash
ssh -i ~/.ssh/finqa.pem ubuntu@<host>
```

**[ec2]** Install Docker, Compose and the AWS CLI, then log out so that your user may run `docker`:

```bash
cd financial-agent-project && bash cloud/ec2_setup.sh && exit
```

**[ec2]** Log in again. Create `.env` with `SEC_USER_AGENT` (no API key is needed on the instance),
then build the image (about 5 minutes):

```bash
cd financial-agent-project && cp .env.example .env && nano .env
```

```bash
docker compose build
```


## 3. Database of every SEC filer (~9 hours)

**[ec2]** Download SEC's bulk files (about 3 GB, a few minutes):

```bash
bash cloud/fetch_bulk.sh
```

**[ec2]** Run the whole pipeline in the background. It keeps running after you log out. If it stops,
start it again and it skips the work already done:

```bash
nohup bash cloud/run_pipeline.sh > data/bulk/pipeline.log 2>&1 &
```

```bash
tail -f data/bulk/pipeline.log data/bulk/download.log
```

What `cloud/run_pipeline.sh` does, with our timings:

| Step | Command | Time |
|---|---|---|
| 1. Spark facts job: XBRL JSON → Parquet | `spark/facts_job.py` | 40 s |
| 2. Load figures into Postgres | `python -m finqa.load_bulk facts` | ~1 min |
| 3. List every 10-Q since 2019 | `python -m finqa.filings manifest` | 20 s |
| 4. Download the 10-Qs (8 requests/s; SEC allows 10) | `python -m finqa.filings download` | ~5 h |
| 5. Spark text job: MD&A → passages + embeddings, per finished batch | `spark/text_job.py` | ~8 h, alongside 4 |
| 6. Load passages into Postgres | `python -m finqa.load_bulk text` | minutes per batch |

Options: `CORES=8` uses fewer Spark cores. `FIRST_YEAR=2021` covers fewer years, so there is less to
download.

**[ec2]** When the log says `done`, check the counts:

```bash
docker compose exec db psql -U finqa -c "SELECT (SELECT count(*) FROM companies) companies, (SELECT count(*) FROM documents) documents, (SELECT count(*) FROM figures) figures, (SELECT count(*) FROM chunks) chunks, (SELECT count(*) FROM documents WHERE has_text) with_text"
```

Expected counts with SEC data as of 23 November 2026 (a later run finds more filings):

| | companies | documents | figures | chunks | with_text |
|---|---|---|---|---|---|
| after step 3 | 9,695 | 140,436 | 3,022,763 | 4,507,537 | 101,650 |
| + step 4 (FinanceBench), as in the report's table | 9,695 | 140,520 | 3,022,763 | 4,550,888 | 101,734 |
| + our E6 update run | 9,698 | 140,612 | 3,025,507 | 4,552,838 | 101,787 |

**[ec2]** Optional: copy the data lake to S3 (needs the instance profile):

```bash
bash cloud/backup_to_s3.sh <your-bucket>
```


## 4. FinanceBench filings (~40 minutes)

The 84 FinanceBench PDFs are parsed and embedded on the laptop (faster per core) and written into the
EC2 database through an SSH tunnel. The question files are already in `data/financebench/` (from
github.com/patronus-ai/financebench, CC-BY-NC 4.0).

**[laptop]** Open the tunnel: local port 5433 → Postgres on the instance. Port 5432 is never open to the
internet. Then point this terminal at the cloud database. Every later laptop command needs both:

```bash
ssh -i ~/.ssh/finqa.pem -f -N -L 5433:localhost:5432 ubuntu@<host>
```

```bash
export DATABASE_URL=postgresql://finqa:finqa@localhost:5433/finqa
```

**[laptop]** Download the PDFs (about 160 MB), then load them (84 documents, 43,351 passages). Both skip
what is already done:

```bash
.venv/bin/python -m finqa.pdf_docs --download && .venv/bin/python -m finqa.pdf_docs
```


## 5. Answer key (optional, ~5 minutes)

`eval/answer_key_v2.jsonl` is committed. To rebuild it and check it against the filings:

**[ec2]**

```bash
docker compose run --rm -T api python eval/build_answer_key.py
```

It must report 60/60 verified. M01 and M02 ask about "the latest quarter", which was Q3 2026 when we
built the key. On a later date they move to a newer quarter.


## 6. E1: accuracy of every system and model

Each run appends one line per answer to `eval/results/<set>/<system>__<model>.jsonl`. A run that
stops picks up where it left off, without paying twice. Run these on the laptop, with the tunnel
from step 4 open and `DATABASE_URL` exported.

Systems:
- **A**: our workflow.
- **A0**: A with template answers (no writer LLM).
- **A2**: workflow version 2, where document QA also gets the filing's three financial statements.
- **C**: simple RAG over the correct filing.
- **N**: closed book, only the question.

Models:
- `--llm claude --model claude-haiku-5-5`
- `--llm qwen`: Qwen2.5-7B via mlx
- `--llm qwen-3b`: Qwen2.5-3B via mlx

Haiku samples its answers, so every Haiku combination runs three times; `--repeat 2` and `--repeat 3`
write files ending in `__r2` and `__r3`. Qwen decodes greedily, so it runs once.

**[laptop]** Our question set, test split (50 questions):

```bash
for r in 1 2 3; do for s in A A0 A2 C N; do .venv/bin/python eval/run_experiments.py run --set v2 --split test --system $s --llm claude --model claude-haiku-5-5 --repeat $r; done; done
```

```bash
for m in qwen qwen-3b; do for s in A A0 C N; do .venv/bin/python eval/run_experiments.py run --set v2 --split test --system $s --llm $m; done; done
```

**[laptop]** FinanceBench (150 questions; Qwen takes about 1 hour per combination):

```bash
for r in 1 2 3; do for s in A A2 C N; do .venv/bin/python eval/run_experiments.py run --set financebench --system $s --llm claude --model claude-haiku-5-5 --repeat $r; done; done
```

```bash
for m in qwen qwen-3b; do for s in A C N; do .venv/bin/python eval/run_experiments.py run --set financebench --system $s --llm $m; done; done
```

**[laptop]** Is the test data in a large model's training data? Run closed book with Opus 5.5 (about
$3.40 for both sets):

```bash
for set in v2 financebench; do .venv/bin/python eval/run_experiments.py run --set $set --split test --system N --llm claude --model claude-opus-5-5; done
```

(All 150 FinanceBench questions are in the test split, so `--split test` changes nothing there.)

**[ec2]** Qwen2.5-3B on the instance's CPU via Ollama (system A, our test set). This run also gives the
E3 step timings. The first command waits until the models are pulled:

```bash
docker compose up -d ollama ollama-pull && docker compose logs -f ollama-pull
```

```bash
docker compose run --rm -T api python eval/run_experiments.py run --set v2 --split test --system A --llm ollama-3b
```

**[laptop]** Copy that result file to the laptop, so it is graded with the others:

```bash
rsync -av -e "ssh -i ~/.ssh/finqa.pem" "ubuntu@<host>:financial-agent-project/eval/results/v2/A__openai_qwen2.5_3b-instruct.jsonl" eval/results/v2/
```

Rough times per combination:

| Model | Time |
|---|---|
| Haiku | 10-30 min |
| Qwen on the Mac | 30-60 min |
| Ollama on the EC2 CPU | about 30 min |


## 7. Grading and the grader check

**[laptop]** Grade every result file. Numeric answers are graded by code. "Why" answers, FinanceBench
answers and declines are graded by an LLM (`eval/judge.py`, Haiku 5.5). Answers already graded are
skipped:

```bash
.venv/bin/python eval/run_experiments.py grade --set v2 && .venv/bin/python eval/run_experiments.py grade --set financebench
```

**[laptop]** Grader check: Sonnet 5.5 regrades 300 random LLM grades. The command prints the agreement,
Cohen's kappa and the confusion matrix. It writes them to `eval/results/grader_agreement.json`, and
writes the sample to `eval/results/grader_check.csv`, whose `human` column is left empty for a person
to fill in:

```bash
.venv/bin/python eval/run_experiments.py agreement --model claude-sonnet-5-5 --limit 300
```


## 8. E2-E6: retrieval, latency, load, scaling, updates

**E2, retrieval (no LLM).** [laptop, tunnel open] BM25 vs semantic vs hybrid on the correct filing.
Writes `eval/results/retrieval/{v2,financebench}.json`:

```bash
.venv/bin/python eval/retrieval_eval.py
```

**E3, latency per step.** There is nothing to run. Every system-A answer stores its step timings; the
report uses the Ollama run on EC2 from step 6.

**E4, load test without the LLM.** [ec2] 1, 10 and 50 concurrent users for 30 s each:

```bash
docker compose run --rm -T api python eval/load_test.py --users 1 10 50 --seconds 30 && mv eval/results/load_test.json eval/results/load_test_c7i.8xlarge.json
```

**E5, Spark scaling.** [ec2] The text job on a fixed sample of 10-Qs and the facts job on all 20,609
files, each on 1 to 32 cores. It takes about 20 minutes; run it while nothing else is using the
cores:

```bash
nohup bash cloud/scaling_experiment.sh > data/bulk/scaling.log 2>&1 &
```

```bash
cp data/bulk/scaling.csv eval/results/
```

**E6, update with new filings.** [ec2] Adds the 10-Qs filed since the last load and times every step
(a few minutes). It downloads SEC's bulk files again and writes `eval/results/update_<date>.csv`. The
second command counts 10-Qs per filing day, to estimate how busy days get:

```bash
nohup bash cloud/update.sh > data/bulk/update.log 2>&1 &
```

```bash
docker compose run --rm -T api python eval/filings_per_day.py data/bulk/submissions.zip
```

**[laptop]** Fetch the E4-E6 files:

```bash
rsync -av -e "ssh -i ~/.ssh/finqa.pem" "ubuntu@<host>:financial-agent-project/eval/results/load_test_*.json" "ubuntu@<host>:financial-agent-project/eval/results/scaling.csv" "ubuntu@<host>:financial-agent-project/eval/results/update_*.csv" "ubuntu@<host>:financial-agent-project/eval/results/filings_per_day.csv" eval/results/
```


## 9. All tables in one file

**[laptop]** Write `eval/RESULTS_v2.md` from everything in `eval/results/`. No database or LLM is
needed. The report and slides take their numbers from this file, and with the committed result
files it reproduces every table:

```bash
.venv/bin/python eval/summarize.py
```

Expected accuracy (our test set: 50 questions; FinanceBench: 150; Haiku: mean ± std of three runs):

| | Haiku 5.5 | Qwen2.5-7B (Mac) | Qwen2.5-3B (Mac) |
|---|---|---|---|
| A, our set | 96.0% ± 0.0 | 84% | 62% |
| A0, our set | 96.0% ± 0.0 | 84% | 62% |
| A2, our set | 96.0% ± 0.0 | – | – |
| C, our set | 68.7% ± 1.2 | 38% | 40% |
| N, our set | 30.7% ± 1.2 | 14% | 18% |
| A, FinanceBench | 69.1% ± 1.0 | 16% | 14.7% |
| A2, FinanceBench | 74.9% ± 1.0 | – | – |
| C, FinanceBench | 54.4% ± 1.4 | 23.3% | 23.3% |
| N, FinanceBench | 21.3% ± 1.3 | 8% | 2% |

Other headline numbers:

| Result | Value |
|---|---|
| Opus 5.5 closed book (N) | 62% on our set, 62.7% on FinanceBench |
| Qwen2.5-3B on the EC2 CPU (Ollama), system A | 54% |
| Retrieval, hybrid, our "why" questions in MD&A | hit@1 0.50, MRR 0.61 |
| Retrieval, hybrid, FinanceBench | hit@10 0.65, MRR 0.40 |
| Load test (one process, 10 users) | 285 questions/s |
| Spark scaling, 32 cores vs 1 | text job 8.5x faster, facts job 7.0x |
| Update run | 92 new 10-Qs in 301 s |
| Grader check | 89% agreement with Sonnet, kappa 0.84 |

`.venv/bin/python eval/error_analysis.py` shows how the FinanceBench answers change from version 1 (A)
to version 2 (A2).


## 10. Serve the app and shut down

**[ec2]** Start the app, then open `http://<host>:8501`. The first start pulls the Qwen models, as in
step 1:

```bash
docker compose up -d
```

**[ec2]** Before stopping the instance, stop the containers so that Postgres shuts down cleanly:

```bash
docker compose stop
```

**[aws]** Instance state → **Stop**, not Terminate. A stopped instance costs only its disk (~$0.65/day).
At the next start the public DNS name changes, so update `<host>`, and update the "My IP" rules if
your IP has changed. At the end of the project, **Terminate** the instance (this deletes the disk) and
delete the S3 bucket.


## What can differ when you rerun

- **Claude answers vary.** Local models run at temperature 0; Claude uses the API's default sampling.
  That is why Haiku runs three times. The committed result files are the ones behind the reported
  numbers.
- **SEC data grows.** A later step 3 finds more filings, and M01/M02 move to a newer quarter. In that
  case rebuild the answer key (step 5).
- **Timings depend on the machine.** E3-E6 were measured on a c7i.8xlarge in us-east-1 with nothing
  else running. Laptop runs through the tunnel add network time to every database call. A rerun on
  30 November gave E5 within 5% of the report (text job 9.2x, facts job 6.8x on 32 cores). E4 came out
  lower: about 205 questions/s at 10 users instead of 285. About 60% of each E4 request is opening
  a new database connection, so E4 is sensitive to how fast the machine opens connections.
- **The grader is an LLM.** Its agreement with Sonnet is in `eval/results/grader_agreement.json`. The
  human check of `eval/results/grader_check.csv` is still open.


## Versions used

| Component | Version |
|---|---|
| Python | 3.12 |
| Postgres + pgvector | `pgvector/pgvector:pg16` image |
| Ollama | `ollama/ollama:0.6.2` image; `qwen2.5:3b-instruct`, `qwen2.5:7b-instruct` |
| PySpark | 4.3.0 (local mode, Java from Debian's `default-jre-headless`) |
| fastembed | 0.9.1, `sentence-transformers/all-MiniLM-L6-v2` (384 dims) |
| anthropic | 2.9.0; `claude-haiku-5-5` (system and grader), `claude-sonnet-5-5` (grader check), `claude-opus-5-5` (closed-book check) |
| mlx-lm | 0.32.2; `mlx-community/Qwen2.5-7B-Instruct-4bit`, `mlx-community/Qwen2.5-3B-Instruct-4bit` |
| psycopg / pgvector | 3.3.9 / 0.5.1 |
| pypdf | 7.1.1 |
| FastAPI / Streamlit | 0.163.1 / 1.67.0 |
| EC2 | c7i.8xlarge, Ubuntu 26.04 LTS, 250 GB gp3, us-east-1 |

The `requirements*.txt` files pin these versions.
