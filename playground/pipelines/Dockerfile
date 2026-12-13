# Copyright (c) 2022 Nitro Agility S.r.l.
# SPDX-License-Identifier: Apache-2.0
#
# The playground's simulated pipelines (README, Open Decision Lineage): they follow the decision log and
# send Open Decision Lineage spans to Permguard Admin.

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
USER 65532:65532
# The compliance desk serves its catalog here.
EXPOSE 14380
ENTRYPOINT ["python", "-I", "/app/app.py"]
