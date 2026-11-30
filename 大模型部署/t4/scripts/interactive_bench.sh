curl --noproxy '*' -sS http://10.157.64.9:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer c93c5bf091ed16416e6d761ec4e9b2e2dca5311ec0e347f272d9e108c5df9805" \
  -d '{
    "model": "qwen3.8-27b",
    "messages": [
      {
        "role": "system",
        "content": "你是一个专业的AI助手。"
      },
      {
        "role": "user",
        "content": "你好，请介绍一下你自己。"
      }
    ],
    "temperature": 0.7,
    "max_tokens": 512,
    "stream": false
  }' | python3 -m json.tool



  curl --noproxy '*' -sS http://10.157.127.9:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer c93c5bf091ed16416e6d761ec4e9b2e2dca5311ec0e347f272d9e108c5df9805" \
  -d '{
    "model": "qwen3.8-27b",
    "messages": [
      {
        "role": "user",
        "content": "你好，请介绍一下你自己。"
      }
    ],
    "temperature": 0.7,
    "max_tokens": 512,
    "stream": false
  }' | jq -r '.choices[0].message.content'