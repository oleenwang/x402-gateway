#!/bin/bash
# 把 v2 规范关键章节传回本地（base64 分块，避免远端输出截断）
OUT=/tmp/x402spec
python3 - <<'PY'
import base64,re
s=open('/tmp/x402spec/spec-v2.md',encoding='utf-8').read()
# 抽取：PaymentRequirements / Resource / accepts / error 码 / 传输 章节
keep=[]
for m in re.finditer(r'^#{1,3} .*$',s,re.M):
    keep.append(m.start())
def sect(title_kw, n=6000):
    for i,m in enumerate(re.finditer(r'^#{1,3} .*$',s,re.M)):
        if title_kw.lower() in m.group(0).lower():
            end=re.finditer(r'^#{1,3} .*$',s,re.M).__next__() if False else None
            # 取到下一个同级标题
            allm=list(re.finditer(r'^#{1,3} .*$',s,re.M))
            idx=allm.index(m)
            stop=allm[idx+1].start() if idx+1<len(allm) else len(s)
            return s[m.start():stop][:n]
    return ''
parts=[]
for kw in ['PaymentRequirements','Resource','accepts','error','Transport','HTTP','settlement','Discovery','x402Version']:
    t=sect(kw,4000)
    if t: parts.append('#'*20+' '+kw+' '+'#'*20+'\n'+t)
blob='\n\n'.join(parts)
open('/tmp/x402spec/extract.txt','w',encoding='utf-8').write(blob)
print('extract',len(blob))
b=base64.b64encode(blob.encode()).decode()
# 分块写到 /tmp 并 cat 输出
CH=1800
parts_b=[b[i:i+CH] for i in range(0,len(b),CH)]
with open('/tmp/x402spec/chunks.txt','w') as f:
    for c in parts_b: f.write(c+'\n')
print('chunks',len(parts_b))
PY
echo "=== 传出 ==="
cat /tmp/x402spec/chunks.txt
