#!/bin/sh
# SeaweedFS all-in-one (master + volume + filer + S3 gateway) for Xeno.
# The S3 identity is rendered from env so no credentials live in the repo.
set -eu

: "${S3_ACCESS_KEY:?S3_ACCESS_KEY must be set}"
: "${S3_SECRET_KEY:?S3_SECRET_KEY must be set}"

mkdir -p /data/master /etc/seaweedfs
cat > /etc/seaweedfs/s3.json <<EOF
{
  "identities": [
    {
      "name": "xeno",
      "credentials": [{"accessKey": "${S3_ACCESS_KEY}", "secretKey": "${S3_SECRET_KEY}"}],
      "actions": ["Admin", "Read", "Write", "List", "Tagging"]
    }
  ]
}
EOF

# 1 GB volumes, no preallocation and an auto volume count keep disk usage
# proportional to what is actually stored on a single-disk laptop.
exec weed -logtostderr=true server \
    -ip=127.0.0.1 \
    -ip.bind=0.0.0.0 \
    -dir=/data \
    -master.dir=/data/master \
    -master.volumeSizeLimitMB="${SEAWEED_VOLUME_SIZE_MB:-1024}" \
    -volume.max=0 \
    -filer \
    -s3 \
    -s3.port=8333 \
    -s3.config=/etc/seaweedfs/s3.json
