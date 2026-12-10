FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV DEEPSEEK_API_KEY=""
ENV DEEPSEEK_BASE_URL="https://api.deepseek.com"
ENV PYTHONPATH=/app/generative_agents
ENV PORT=5001
ENV HF_HOME=/app/preloaded_hf

# 確保 checkpoints / results 目錄存在
RUN mkdir -p /app/generative_agents/results/checkpoints

# 預載 HuggingFace embedding model（bake 入 image，runtime 唔使 download）
RUN python3 -c "\
from sentence_transformers import SentenceTransformer; \
model = SentenceTransformer('BAAI/bge-small-zh-v1.5'); \
print(f'Preloaded: {model.get_sentence_embedding_dimension()} dims') \
"

# 啟動 script：從 Git 追蹤嘅 data/story_templates 同步內建範本故事去 volume（唔覆蓋進度），然後 start server
RUN echo '#!/bin/bash\n\
shopt -s nullglob\n\
DEST="/app/generative_agents/results/checkpoints"\n\
SRC="/app/generative_agents/data/story_templates"\n\
mkdir -p "$DEST"\n\
if [ -d "$SRC" ]; then\n\
  for d in "$SRC"/*/; do\n\
    name=$(basename "$d")\n\
    if [ ! -f "$DEST/$name/story.json" ] || [ ! -f "$DEST/$name/sim_config.json" ]; then\n\
      echo "Copying built-in story: $name"\n\
      cp -r "$d" "$DEST/"\n\
    fi\n\
  done\n\
fi\n\
cd /app/generative_agents && exec gunicorn story_weaver.gameui.game_server:app --bind 0.0.0.0:$PORT --workers 1 --threads 24 --timeout 300\n\
' > /app/start.sh && chmod +x /app/start.sh

EXPOSE 5001
CMD ["/app/start.sh"]
