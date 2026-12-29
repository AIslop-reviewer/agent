#!/usr/bin/env python3
import json,os,pathlib,subprocess,sys,re
ROOT=pathlib.Path.home()/'.local/share/pr-reviewer'; REPO='dyaskur/planetlogi'; n=int(sys.argv[1])
def gh(*args): return subprocess.run(['gh',*args],check=True,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=60).stdout
def api(path,*args): return json.loads(gh('api',path,*args))
def update(cid,body): api(f'repos/{REPO}/issues/comments/{cid}','-X','PATCH','-f',f'body={body}')
def limit_error(text): return bool(re.search(r'(?i)(rate.?limit|quota.?exceeded|insufficient.?quota|usage.?limit|credit.{0,40}(exhaust|limit|insufficient)|model_not_in_plan|http\s*(402|429)|status.?code.?[:= ]+\s*(402|429))',text))
pr=api(f'repos/{REPO}/pulls/{n}')
if pr['state']!='open' or pr.get('draft'): sys.exit(0)
sha=pr['head']['sha']; marker=f'<!-- pr-agent-status:{sha} -->'
comments=json.loads(gh('api',f'repos/{REPO}/issues/{n}/comments','--paginate','--slurp')); comments=[c for page in comments for c in page]
old=[c for c in comments if marker in c['body'] and c['user']['login'].lower()=='aislop-reviewer']
if old and 'Review complete' in old[-1]['body']: sys.exit(0)
body=marker+'\nPR-Agent review in progress. Please wait for the review to complete before merging.'
if old: cid=old[-1]['id']; update(cid,body)
else: cid=api(f'repos/{REPO}/issues/{n}/comments','-f',f'body={body}')['id']
try:
 env=os.environ.copy(); env.update({'OPENAI__KEY':json.loads((pathlib.Path.home()/'.commandcode/auth.json').read_text())['apiKey'],'OPENAI__API_BASE':'https://api.commandcode.ai/provider/v1','GITHUB__USER_TOKEN':gh('auth','token').strip(),'CONFIG__MODEL':'openai/deepseek/deepseek-v4.1-flash','CONFIG__CUSTOM_MODEL_MAX_TOKENS':'100000','CONFIG__FALLBACK_MODELS':'[]','CONFIG__USE_REPO_SETTINGS_FILE':'false','CONFIG__USE_GLOBAL_SETTINGS_FILE':'false','CONFIG__PERSISTENT_INLINE_COMMENTS':'true','PR_REVIEWER__ENABLE_REVIEW_LABELS_SECURITY':'false','PR_REVIEWER__ENABLE_REVIEW_LABELS_EFFORT':'false'})
 result=subprocess.run([str(pathlib.Path.home()/'.local/share/pr-agent-venv/bin/pr-agent'),f'--pr_url=https://github.com/{REPO}/pull/{n}','review'],env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=900)
 (ROOT/f'pr-agent-{n}.log').write_text(result.stdout)
 if result.returncode:
  if limit_error(result.stdout): raise RuntimeError('provider_limit')
  raise RuntimeError('review_failed')
 current=api(f'repos/{REPO}/pulls/{n}')
 if current['head']['sha']!=sha or current['state']!='open': raise RuntimeError('head_changed')
 update(cid,marker+'\nReview complete for this commit. Please review the PR-Agent findings before merging.')
except Exception as e:
 reason=str(e)
 msg=('Command Code rate, quota, or model-plan limit reached. Review is incomplete; please wait before merging. The reviewer will retry.' if reason=='provider_limit' else 'PR-Agent could not complete this review. Please wait before merging; the reviewer will retry.')
 update(cid,marker+'\n'+msg); print('PR',n,'failed:',reason,file=sys.stderr); sys.exit(1)
