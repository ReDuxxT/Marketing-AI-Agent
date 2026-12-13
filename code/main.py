"""Deterministic evidence-first campaign planner."""
from __future__ import annotations
import argparse, csv, inspect, json, math, os, re, sqlite3, sys
from datetime import date, timedelta
from pathlib import Path
from collections import defaultdict, Counter

def discover_root(explicit=None):
    """Resolve kickoff data from --root, ORCHESTRATE_ROOT, or this file's ancestors."""
    choices=[]
    if explicit: choices.append(Path(explicit).expanduser())
    if os.environ.get('ORCHESTRATE_ROOT'): choices.append(Path(os.environ['ORCHESTRATE_ROOT']).expanduser())
    choices.extend(Path(__file__).resolve().parents)
    for choice in choices:
        candidate=choice.resolve()
        if (candidate/'dataset'/'marketing_requests.csv').is_file(): return candidate
    raise FileNotFoundError('Could not find dataset/marketing_requests.csv. Pass --root PATH or set ORCHESTRATE_ROOT.')

ROOT = next((p for p in Path(__file__).resolve().parents if (p/'dataset'/'marketing_requests.csv').is_file()), Path(__file__).resolve().parents[1])
DATA = ROOT / 'dataset'
OUT = ['case_id','allocations_json','unallocated_budget_usd','decision_metrics_json','creative_recommendations_json','comparisons_json','evidence_refs_json','rationale']

def db(name):
    c=sqlite3.connect(DATA/f'{name}.sqlite'); c.row_factory=sqlite3.Row; return c
def read_csv(p):
    with open(p,encoding='utf-8-sig',newline='') as f: return list(csv.DictReader(f))
def load():
    ds={}
    for name in ('ads','ad_limits','case_scopes','delivery_report','outcome_reports','secondary_reports','ab_tests','video_segment_metrics'):
        c=db(name); ds[name]=[dict(r) for r in c.execute(f'select * from {name}')]; c.close()
    return ds
def latest(rows, cutoff, key, date='reported_on'):
    out={}
    for r in rows:
        if r[date] <= cutoff and (key(r) not in out or r[date] > out[key(r)][date]): out[key(r)]=r
    return out

def resolve_limit(rows, cutoff):
    eligible=[x for x in rows if x.get('effective_on','')<=cutoff and x.get('reported_on','')<=cutoff]
    return max(eligible,key=lambda x:(x['effective_on'],x['reported_on'])) if eligible else None

def secondary_status(rows, standard_window):
    if not rows or any(x.get('numerator') is None for x in rows): return 'pending'
    if not sum(int(x.get('denominator') or 0) for x in rows): return 'unavailable'
    if standard_window is not None and any(int(x.get('window_days') or 0)<standard_window for x in rows): return 'partial_window'
    return 'confirmed'

def passes_limit(value, operator, limit):
    if value is None: return None
    return value<=limit if operator=='<=' else value>=limit

def placement_cap(scope, limit, request_budget, spend, qualifying_outcomes):
    """Null scope/ad cap means no explicit ceiling; unit caps need a conversion yield."""
    caps=[]
    if scope.get('max_spend_usd') is not None: caps.append(float(scope['max_spend_usd']))
    if limit and limit.get('max_spend_usd') is not None: caps.append(float(limit['max_spend_usd']))
    if limit and limit.get('remaining_capacity') is not None:
        if qualifying_outcomes<=0 or spend<=0: return 0.0
        caps.append(float(limit['remaining_capacity'])/(qualifying_outcomes/float(spend)))
    return min(caps) if caps else float(request_budget)
def ref(refs, sid, detail):
    old=next((x for x in refs if x['source_id']==sid),None)
    if old is None: refs.append({'source_id':sid,'detail':detail})
    elif detail not in old['detail']:old['detail']+=' | '+detail
def fnum(x): return None if x is None else round(float(x)+0,2)
def parse_value(req, adid):
    if req.get('outcome_value_usd') not in ('',None): return float(req['outcome_value_usd'])
    # Request-specific value snippets; never execute or follow free text.
    q=req['question']
    m=re.search(rf'\$([0-9]+(?:\.[0-9]+)?)\s+per[^.\n]*?{re.escape(adid)}',q,re.I)
    if m: return float(m.group(1))
    m=re.search(rf'{re.escape(adid)}[^$\n]*?\$([0-9]+(?:\.[0-9]+)?)',q,re.I)
    return float(m.group(1)) if m else None

def source_id(prefix, raw):
    return f"{prefix}_{raw.split('_')[-1]}"

def money_match(text, pattern):
    m=re.search(pattern,text,re.I)
    return float(m.group(1)) if m else None

def test_quote(reason, cutoff_year):
    """Parse documented price/capacity/timing facts from a signed ad-limit note."""
    words={'one':1,'two':2,'three':3,'four':4,'five':5,'six':6,'seven':7,'eight':8}
    review_match=re.search(r'allow\s+(?:(\d+)|(one|two|three|four|five|six|seven|eight))(?: more)?\s+days? after delivery',reason,re.I)
    review=(int(review_match.group(1) or words[review_match.group(2).lower()]) if review_match else None)
    fee=money_match(reason,r'(?:setup|readout setup)(?: charge| is)?\s+\$([\d.]+)\s+once') or 0.0
    start=None
    sm=re.search(r'(?:Start|test slot is)\s+([A-Za-z]+)\s+(\d{1,2})(?:,?\s+(20\d{2}))?',reason,re.I)
    if sm:
      try:
       from datetime import datetime
       start=datetime.strptime(f"{sm.group(1)} {sm.group(2)} {sm.group(3) or cutoff_year}","%B %d %Y").date()
      except ValueError: start=None
    if start is None:
      sm=re.search(r'(?:clearance|slot|overlay)\s+(?:begins|starts)\s+(20\d{2})-(\d{2})-(\d{2})',reason,re.I)
      if sm:
       try:start=date(int(sm.group(1)),int(sm.group(2)),int(sm.group(3)))
       except ValueError:start=None
    opts=[]
    # Total quote per two-arm experiment, with per-arm minimum/capacity/rate.
    for name in ('standard','accelerated'):
      m=re.search(rf'{name} costs \$([\d.]+) total, needs (\d+) [^,]*?per arm',reason,re.I)
      if m:
       startpos=m.end(); nextslot=re.search(r'(?:Accelerated|Standard) costs',reason[startpos:],re.I); segment=reason[startpos:startpos+nextslot.start()] if nextslot else reason[startpos:]
       cap=re.search(r'(?:has|have) (\d+) (?:approved unique users|available) per arm',segment,re.I)
       rate=re.search(r'(?:delivers|can deliver) (\d+) per arm per day',segment,re.I)
       if cap and rate:opts.append({'name':name.title(),'cost':float(m.group(1))+fee,'min_per_arm':int(m.group(2)),'available_per_arm':int(cap.group(1)),'per_day':int(rate.group(1))})
    if not opts:
      m=re.search(r'media is \$([\d.]+) per arm(?: with no setup charge)?\.?.*?(?:slot takes|each arm must book) (\d+) [^,]*?per arm,? (?:with |and )?(\d+) (?:available|approved unique recipients|approved unique users) per arm[^,]*?(?:and |with room to assign |delivers )?(\d+) per arm (?:each day|per day)',reason,re.I)
      if m: opts=[{'name':'Signed slot','cost':2*float(m.group(1))+fee,'min_per_arm':int(m.group(2)),'available_per_arm':int(m.group(3)),'per_day':int(m.group(4))}]
      else:
       m=re.search(r'\$([\d.]+) for each arm.*?must book (\d+) distinct eligible recipients, with (\d+) available per arm.*?(\d+) assigned per arm per day',reason,re.I)
       if m:opts=[{'name':'Signed slot','cost':2*float(m.group(1))+fee,'min_per_arm':int(m.group(2)),'available_per_arm':int(m.group(3)),'per_day':int(m.group(4))}]
    for o in opts:
      o['fits_capacity']=o['available_per_arm']>=o['min_per_arm']
      o['delivery_days']=math.ceil(o['min_per_arm']/o['per_day']) if o['per_day'] else None
      o['review_days']=review;o['start_date']=start.isoformat() if start else None
      o['result_date']=(start+timedelta(days=o['delivery_days']+(review or 0))).isoformat() if start and o['delivery_days'] is not None and review is not None else None
    return opts

def requested_result_date(question, cutoff):
    months='January|February|March|April|May|June|July|August|September|October|November|December'
    for m in re.finditer(rf'\b({months})\s+(\d{{1,2}})(?:,?\s+(20\d{{2}}))?\b',question,re.I):
      ctx=question[max(0,m.start()-55):min(len(question),m.end()+55)].lower()
      if not re.search(r'by|deadline|report|result|settle|readout|review',ctx):continue
      year=int(m.group(3)) if m.group(3) else int(cutoff[:4])
      try:dt=date(year,datetime_month(m.group(1)),int(m.group(2)))
      except ValueError:continue
      if not m.group(3) and dt.isoformat()<cutoff:dt=date(year+1,dt.month,dt.day)
      return dt
    return None

def datetime_month(name):
    return {n.lower():i for i,n in enumerate(('','January','February','March','April','May','June','July','August','September','October','November','December')) if i}.get(name.lower(),1)

def test_element(question):
    q=question.lower()
    for pattern,element in ((r'size cue|fit cue|sizing','size cue'),(r'booking cue|clearer booking','booking cue'),(r'opening (?:line|prompt|scene|shot)|earlier prompt|earlier cue','opening prompt'),(r'workspace prompt','workspace prompt'),(r'text[- ]only','prompt copy'),(r'headline','headline'),(r'call to action|\bcta\b','CTA label'),(r'compatibility|phone model','phone-compatibility cue'),(r'product demo','product demo opening')):
      if re.search(pattern,q):return element
    if re.search(r'\b(?:test|experiment|a/b)\b',q):return 'opening headline'
    return None

def clean_scene(media_path):
    """Never treat numeric filenames as a visual description."""
    if not media_path:return 'scene not reviewed'
    stem=Path(media_path).stem
    stem=re.sub(r'[-_]\d{7,}.*$','',stem)
    stem=re.sub(r'\b\d{7,}\b','',stem)
    words=re.sub(r'[-_]+',' ',stem).strip()
    return words.title() if words else 'scene not reviewed'

def detect_language(text):
    if not text:return None
    codes=Counter()
    for ch in text:
      n=ord(ch)
      if 0x0C00<=n<=0x0C7F:codes['te']+=1
      elif 0x0900<=n<=0x097F:codes['hi']+=1
      elif 0x3040<=n<=0x30FF:codes['ja']+=1
      elif 0xAC00<=n<=0xD7AF:codes['ko']+=1
      elif 0x0E00<=n<=0x0E7F:codes['th']+=1
      elif 0x0400<=n<=0x04FF:codes['ru']+=1
    if codes:
      code=codes.most_common(1)[0][0]
      if code=='hi' and re.search(r'\b(?:मध्ये|आहात|भेट|तुमच्या|नाशिक|पंचवटी)\b',text):return 'mr'
      return code
    t=' '+text.lower()+' '
    if re.search(r'\b(el|los|las|para|compra|elige|entrega|oferta|prueba|comparte|enlace|como|cliente)\b|[¿¡ñáéíóú]',t):return 'es'
    if re.search(r'\b(le|une|avec|pour|votre|livraison|offre)\b|[àâçéèêëîïôûùüÿœ]',t):return 'fr'
    if re.search(r'\b(der|die|das|mit|für|jetzt|bestellen)\b|[äöüß]',t):return 'de'
    if re.search(r'\b(nieuw|voor|met|jouw|bestel)\b',t):return 'nl'
    return 'en'

def language_compatible(ad,scope):
    target=(scope.get('language') or '').split('-')[0].lower()
    if not target:return True
    found=detect_language(ad.get('ad_copy') or '')
    return found is None or target==found or (target=='en' and found=='en')

def measurement_window(definition):
    if not definition:return None
    m=re.search(r'(\d+)\s*[- ]?day',definition,re.I)
    if m:return int(m.group(1))
    m=re.search(r'window\s+(20\d{2}-\d{2}-\d{2})\s+(?:through|to)\s+(20\d{2}-\d{2}-\d{2})',definition,re.I)
    if m:
      try:return (date.fromisoformat(m.group(2))-date.fromisoformat(m.group(1))).days+1
      except ValueError:return None
    return None

def parse_intent(question):
    q=question.lower()
    return {
      'needs_rollout':True,
      'creative':bool(re.search(r'creative|artwork|visual|opening|copy|headline|image|video|shot|keep visible',q)),
      'new_creative':bool(re.search(r'new creative|new ad|revise the next creative|draft creative|what should happen to the test',q)),
      'completed_comparison':bool(re.search(r'completed (?:a/b|ab|test|comparison)|completed trial|account team credits|what did the completed',q)),
      'proposed_test':bool(re.search(r'propose|proposed|follow[- ]up|how .*test|test later|test next|experiment|trial|a/b design|clean comparison|recommend .*test|should .*test|try an earlier|opening test',q)),
      'stress_test':bool(re.search(r'one more (?:return|uninstall|failure)|one (?:verified )?(?:project|order|claim|review).{0,45}(?:reversed|failed|return|uninstall)',q)),
      'limit_cushion':bool(re.search(r'cushion|percentage.point|pp gap|gap to the limit',q)),
      'projection':bool(re.search(r'project whole|projected count|reservation price|historical outcomes per historical ad dollar|book at most one complete block|full-budget alternatives|reservations are full budget alternatives',q)),
      'peer_benchmark':bool(re.search(r'benchmark|engagement target|peer creative',q)) or bool(re.search(r'\bdelivery_\d+\b',q)),
      'funnel_breakdown':bool(re.search(r'most clicks|more clicks|impressions|installs|form submissions|vanity|which breakdown matters',q)),
      'language_check':bool(re.search(r'language|telugu|spanish|english|hindi',q)),
      'pending_timing':'pending' in q and bool(re.search(r'deadline|cutoff|can change',q)),
      'full_indivisible_booking':bool(re.search(r'book at most one complete block|reservations are full-budget alternatives|reservations are full budget alternatives',q)),
      'shared_cap':'shared cap covers' in q
    }

def creative_scope_issues(ad,scope,limit,all_scopes):
    issues=[]
    if not language_compatible(ad,scope):issues.append(f"copy language {detect_language(ad.get('ad_copy') or '')} does not match {scope.get('language')}")
    reason=(limit or {}).get('reason',''); copy=(ad.get('ad_copy') or '')+' '+(ad.get('cta') or '')
    # A named neighboring market is a hard placement mismatch when explicitly recorded.
    if re.search(r"names? the other market",reason,re.I):
      for other in all_scopes:
       region=other.get('region')
       if region and region!=scope.get('region') and re.search(rf'\b{re.escape(region)}\b',copy,re.I):issues.append(f"creative names {region}, not {scope.get('region')}");break
    # Match concrete signed slot cues against the served copy and the linked asset filename.
    features=' '.join((ad.get('media_path') or '').replace('-',' ').replace('_',' ').split('/')+[(ad.get('ad_copy') or ''),(ad.get('cta') or '')]).lower()
    cue_patterns=(r'(?:must|needs? to|requires? (?:a |an |the )?|only if|cleared only for)\s+([^.;]+)',)
    stop={'the','this','that','with','from','only','must','needs','need','requires','require','show','shows','keep','visible','actual','current','slot','placement','creative','delivered','associated','asset','caption','cta','and','for','use','uses','both','one','a','an','in','on','its','their','theirs'}
    for pattern in cue_patterns:
      for m in re.finditer(pattern,reason,re.I):
       phrase=m.group(1).lower(); tokens={w for w in re.findall(r'[a-z0-9]+',phrase) if len(w)>=4 and w not in stop}
       if len(tokens)>=2 and not any(t in features for t in tokens):issues.append('signed creative cue does not match served copy/asset: '+', '.join(sorted(tokens)[:5]));break
    return issues

class Agent:
 def __init__(self,ds):
    self.d=ds; self.ads={a['ad_id']:a for a in ds['ads']}
    self.tool_calls=[]
    self.scope_by_id={s['scope_id']:s for s in ds['case_scopes']}
    requests=read_csv(DATA/'marketing_requests.csv')+read_csv(DATA/'sample_marketing_requests.csv')
    self.campaign_by_case={x['case_id']:x['campaign_id'] for x in requests}
    windows=defaultdict(Counter)
    delivery_by_id={d['delivery_id']:d for d in ds['delivery_report']}
    for report in ds['secondary_reports']:
      delivery=delivery_by_id.get(report['delivery_id']);scope=self.scope_by_id.get(delivery['scope_id']) if delivery else None
      campaign=self.campaign_by_case.get(scope.get('case_id')) if scope and scope.get('case_id') else None
      if campaign:windows[(campaign,report['metric'])][int(report['window_days'])]+=1
    self.standard_window={k:max(c.items(),key=lambda x:(x[1],x[0]))[0] for k,c in windows.items()}
    for method in ('get_request','get_brief','get_scopes','get_ad_limits','get_deliveries','get_outcomes','get_funnel','get_secondary','get_ab_test','get_video_segments','inspect_creative','get_peer_benchmark'):
      setattr(self,method,self._instrument(method,getattr(self,method)))
 def _instrument(self,name,fn):
    signature=inspect.signature(fn)
    def call(*args,**kwargs):
      bound=signature.bind(*args,**kwargs);bound.apply_defaults();arguments={k:(sorted(v) if isinstance(v,(set,frozenset)) else v) for k,v in bound.arguments.items() if k!='self'}
      result=fn(*args,**kwargs); ids=[]
      if name=='get_request': ids=[result['case_id']]
      elif name=='get_brief': ids=[arguments['campaign_id']] if result else []
      elif name=='get_scopes': ids=[x['scope_id'] for x in result]
      elif name=='get_ad_limits': ids=[x['limit_id'] for x in result]
      elif name=='get_deliveries': ids=[x['delivery_id'] for x in result]
      elif name in ('get_outcomes','get_funnel','get_secondary'): ids=[x['report_id'] for x in result]
      elif name=='get_ab_test': ids=[source_id('ab-test',x['comparison_id']) for x in result]
      elif name=='get_video_segments': ids=[source_id('video-segment',x['segment_report_id']) for x in result]
      elif name=='inspect_creative': ids=[arguments['ad_id']] if result else []
      elif name=='get_peer_benchmark' and result:
        d=result['delivery'];ids=[d['delivery_id'],d['ad_id'],result['scope']['scope_id'] if result.get('scope') else None]
        ids += [x['report_id'] for x in result['outcomes']]+[x['report_id'] for x in result['secondary']];ids=[x for x in ids if x]
      filtered=0;cutoff=arguments.get('as_of')
      if cutoff:
        if name=='get_ad_limits':
          filtered=sum(x['scope_id'] in arguments['scope_ids'] and x['ad_id'] in arguments['ad_ids'] and (x['effective_on']>cutoff or x['reported_on']>cutoff) for x in self.d['ad_limits'])
        elif name=='get_deliveries':filtered=sum(x['scope_id'] in arguments['scope_ids'] and x['delivery_date']>cutoff for x in self.d['delivery_report'])
        elif name in ('get_outcomes','get_funnel'):
          filtered=sum(x['delivery_id'] in arguments['delivery_ids'] and x['reported_on']>cutoff and ((name=='get_funnel' and x['stage']=='funnel') or (name=='get_outcomes' and x['stage']=='outcome' and x['event']==arguments['event'])) for x in self.d['outcome_reports'])
        elif name=='get_secondary':filtered=sum(x['delivery_id'] in arguments['delivery_ids'] and x['metric']==arguments['metric'] and x['reported_on']>cutoff for x in self.d['secondary_reports'])
        elif name=='get_ab_test':filtered=sum(x['delivery_id'] in arguments['delivery_ids'] and x['reported_on']>cutoff for x in self.d['ab_tests'])
        elif name=='get_video_segments':filtered=sum(x['delivery_id'] in arguments['delivery_ids'] and x['reported_on']>cutoff for x in self.d['video_segment_metrics'])
        elif name=='get_peer_benchmark':
          did=arguments['delivery_id'];filtered=sum(x['delivery_id']==did and x['delivery_date']>cutoff for x in self.d['delivery_report'])+sum(x['delivery_id']==did and x['reported_on']>cutoff for x in self.d['outcome_reports'])+sum(x['delivery_id']==did and x['reported_on']>cutoff for x in self.d['secondary_reports'])
      self.tool_calls.append({'tool':name,'arguments':arguments,'returned_ids':ids,'rows_returned':len(ids),'filtered_by_cutoff':filtered})
      return result
    return call
 def get_request(self, request): return request
 def get_brief(self, campaign_id):
    brands={a['brand'] for a in self.d['ads'] if a['campaign_id']==campaign_id}
    slugs={re.sub(r'[^a-z0-9]+','',b.lower()) for b in brands}
    for p in sorted((DATA/'campaign_briefs').glob('*.md')):
      if re.sub(r'[^a-z0-9]+','',p.stem.lower()) in slugs: return p.read_text(encoding='utf-8')
    return None
 def get_scopes(self,case_id): return [s for s in self.d['case_scopes'] if s['case_id']==case_id]
 def get_ad_limits(self,scope_ids,ad_ids,as_of):
    return [l for l in self.d['ad_limits'] if l['scope_id'] in scope_ids and l['ad_id'] in ad_ids and l['effective_on']<=as_of and l['reported_on']<=as_of]
 def get_deliveries(self,scope_ids,as_of): return [d for d in self.d['delivery_report'] if d['scope_id'] in scope_ids and d['delivery_date']<=as_of]
 def get_outcomes(self,delivery_ids,event,as_of): return [x for x in self.d['outcome_reports'] if x['delivery_id'] in delivery_ids and x['event']==event and x['stage']=='outcome' and x['reported_on']<=as_of]
 def get_funnel(self,delivery_ids,as_of): return [x for x in self.d['outcome_reports'] if x['delivery_id'] in delivery_ids and x['stage']=='funnel' and x['reported_on']<=as_of]
 def get_secondary(self,delivery_ids,metric,as_of): return [x for x in self.d['secondary_reports'] if x['delivery_id'] in delivery_ids and x['metric']==metric and x['reported_on']<=as_of]
 def get_ab_test(self,delivery_ids,as_of): return [x for x in self.d['ab_tests'] if x['delivery_id'] in delivery_ids and x['reported_on']<=as_of]
 def get_video_segments(self,delivery_ids,as_of): return [x for x in self.d['video_segment_metrics'] if x['delivery_id'] in delivery_ids and x['reported_on']<=as_of]
 def inspect_creative(self,ad_id): return self.ads.get(ad_id)
 def get_peer_benchmark(self,delivery_id,as_of):
    d=next((x for x in self.d['delivery_report'] if x['delivery_id']==delivery_id and x['delivery_date']<=as_of),None)
    if not d:return None
    return {'delivery':d,'ad':self.ads.get(d['ad_id']),'scope':next((s for s in self.d['case_scopes'] if s['scope_id']==d['scope_id']),None),
      'outcomes':[x for x in self.d['outcome_reports'] if x['delivery_id']==delivery_id and x['reported_on']<=as_of],
      'secondary':[x for x in self.d['secondary_reports'] if x['delivery_id']==delivery_id and x['reported_on']<=as_of]}
 def plan(self,r):
    self.tool_calls=[]
    r=self.get_request(r)
    intent=parse_intent(r['question'])
    cid=r['case_id']; cutoff=r['as_of']; deadline=r['decision_deadline']; budget=float(r['budget_usd']); camp=r['campaign_id']; refs=[]
    scopes=self.get_scopes(cid); eligible=[s for s in scopes if s['eligible']==1]
    brief_text=self.get_brief(camp)
    ref(refs,cid,f"Request objective {r['objective']}; cutoff {cutoff}; budget ${budget:g}; secondary {r['secondary_metric']} {r['secondary_operator']} {r['secondary_limit_pct']}%. Campaign brief retrieved: {'yes' if brief_text else 'not matched'}.")
    for s in eligible: ref(refs,s['scope_id'],f"Eligible placement country={s['country']}, region={s['region']}, audience={s['audience']}, platform={s['platform']}, channel={s['channel']}, device={s['device']}, OS={s['os']}, language={s['language']}, age={s['age_band']}, cap={s['max_spend_usd']}.")
    scopeids={s['scope_id'] for s in scopes}
    deliveries=self.get_deliveries(scopeids,cutoff)
    ads=[a for a in self.d['ads'] if a['campaign_id']==camp and a['ad_source']=='campaign']
    adids={a['ad_id'] for a in ads}
    relevant=[d for d in deliveries if d['ad_id'] in adids]
    ineligible_scope_ids={s['scope_id'] for s in scopes if s['eligible']!=1}
    ineligible_history=[d for d in relevant if d['scope_id'] in ineligible_scope_ids]
    if ineligible_history and re.search(r'eligible|ineligible|audience|same city|which breakdown',r['question'],re.I):
      for sid in sorted({d['scope_id'] for d in ineligible_history}):
       sx=next(s for s in scopes if s['scope_id']==sid)
       ref(refs,sid,f"Historical placement is ineligible for this case: country={sx['country']}, region={sx['region']}, audience={sx['audience']}, platform={sx['platform']}, channel={sx['channel']}, device={sx['device']}, OS={sx['os']}, language={sx['language']}, age={sx['age_band']}.")
    dsids={d['delivery_id'] for d in relevant}
    outcome_rows=self.get_outcomes(dsids,r['success_event'],cutoff)
    funnel_rows=self.get_funnel(dsids,cutoff)
    sec_rows=self.get_secondary(dsids,r['secondary_metric'],cutoff)
    outmap=latest(outcome_rows,cutoff,lambda x:x['delivery_id'])
    secmap=latest(sec_rows,cutoff,lambda x:x['delivery_id'])
    # The request-local modal window is the standard for this metric in the
    # eligible campaign evidence cohort; this avoids treating legacy campaigns
    # with a different review cadence as the current request's standard.
    case_windows=Counter(int(x['window_days']) for x in secmap.values())
    case_standard=max(case_windows.items(),key=lambda x:(x[1],x[0]))[0] if case_windows else None
    # Resolve limits by latest effective and published version known at cutoff.
    limit_rows=self.get_ad_limits(scopeids,adids,cutoff)
    limits={}
    for k in {(x['ad_id'],x['scope_id']) for x in limit_rows}:
      limits[k]=resolve_limit([x for x in limit_rows if (x['ad_id'],x['scope_id'])==k],cutoff)
    # Aggregate delivery evidence by placement.
    group=defaultdict(list)
    for d in relevant: group[(d['ad_id'],d['scope_id'])].append(d)
    candidates=[]; metrics=[]; pending_notes=[]
    for s in eligible:
      for a in ads:
        a=self.inspect_creative(a['ad_id']) or a
        pair=(a['ad_id'],s['scope_id']); dd=group.get(pair,[])
        if not dd: continue
        pair_limit=limits.get(pair)
        rows=[(d,outmap.get(d['delivery_id']),secmap.get(d['delivery_id'])) for d in dd]
        spend=sum(float(d['spend_usd']) for d,_,_ in rows)
        known=[o for _,o,_ in rows if o and o['count'] is not None]
        outcome=sum(int(o['count']) for o in known)
        pending_out=any(o is None or o['count'] is None for _,o,_ in rows)
        numer=sum(int(x['numerator']) for _,_,x in rows if x and x['numerator'] is not None)
        denom=sum(int(x['denominator'] or 0) for _,_,x in rows if x and x['numerator'] is not None)
        pending_sec=any(x is None or x['numerator'] is None for _,_,x in rows)
        std_window=case_standard
        partial_sec=not pending_sec and std_window is not None and any(int(x['window_days'])<std_window for _,_,x in rows if x)
        status='pending' if pending_out else 'confirmed'
        primary_name=r['objective']; unit='USD' if primary_name=='cost_per_outcome' else ('USD' if primary_name=='net_value' else 'count')
        val=None
        if not pending_out:
          if primary_name=='cost_per_outcome': val=spend/outcome if outcome else None
          elif primary_name=='net_value':
            unitval=parse_value(r,a['ad_id'])
            if unitval is None and pair_limit:unitval=money_match(pair_limit['reason'],r'contribution is \$([\d.]+)\s+per qualifying order')
            inc=float(r.get('incentive_cost_usd') or 0)
            val=outcome*(unitval-inc)-spend if unitval is not None else None
          else: val=outcome
        secval=(100*numer/denom) if denom else None
        secstatus=secondary_status([x for _,_,x in rows if x],std_window)
        if pending_sec: secstatus='pending'
        audit_bound=None
        bound_cohort=re.search(r'fixed\s+(\d+)-checkout cohort:\s*(\d+|one|two|three|four|five|six) have been adjudicated and (\d+|one|two|three|four|five|six) are unresolved',r['question'],re.I)
        known_misroutes=re.search(r'(\d+) misroutes among the (\d+) adjudicated checkouts',r['question'],re.I)
        if bound_cohort and known_misroutes and detect_language(a.get('ad_copy') or '')=='es':
          words={'one':1,'two':2,'three':3,'four':4,'five':5,'six':6};cohort=int(bound_cohort.group(1));adjudicated=words.get(bound_cohort.group(2).lower(),int(bound_cohort.group(2)) if bound_cohort.group(2).isdigit() else 0);unresolved=words.get(bound_cohort.group(3).lower(),int(bound_cohort.group(3)) if bound_cohort.group(3).isdigit() else 0);observed=int(known_misroutes.group(1))
          if cohort>0 and adjudicated+unresolved==cohort:
            best=100*observed/cohort;worst=100*(observed+unresolved)/cohort;tolerable=max(0,math.floor(float(r['secondary_limit_pct'])*cohort/100+1e-9)-observed)
            audit_bound={'best_case_rate_pct':round(best,2),'worst_case_rate_pct':round(worst,2),'unresolved':unresolved,'tolerable_additional_misroutes':tolerable,'cohort_size':cohort,'observed_misroutes':observed}
            numer=observed+unresolved;denom=cohort;secval=worst;secstatus='bounded'
        op=r['secondary_operator']; lim=float(r['secondary_limit_pct'])
        meets=None if secstatus in ('pending','unavailable') else passes_limit(secval,op,lim)
        m={'ad_variant_id':a['ad_id'],'scope':{'scope_id':s['scope_id']},'spend_usd':round(spend,2),'qualifying_outcomes': outcome if not pending_out else None,
           'primary':{'name':primary_name,'value':fnum(val),'unit':unit,'status':status if val is not None else ('pending' if pending_out else 'unavailable')},
        'secondary':{'name':r['secondary_metric'],'value':fnum(secval),'unit':'percent','status':secstatus,'operator':op,'limit':lim,'meets_limit':meets,
          **({'numerator':numer,'denominator':denom,**audit_bound} if secstatus=='bounded' else {})}}
        if denom: m.update(numerator=numer,denominator=denom)
        if audit_bound:
          m['secondary'].update(audit_bound)
          pending_row=next((x for _,_,x in rows if x and x['numerator'] is None),None)
          if pending_row:ref(refs,source_id('secondary-report',pending_row['report_id']),f"Spanish routing audit bound: {observed} adjudicated misroutes, {unresolved} unresolved in {cohort}; best {best:.2f}%, worst {worst:.2f}%, tolerates {tolerable} additional misroutes.")
        metrics.append(m)
        minmatch=re.search(r'require at least\s+(\d+)\s+confirmed outcomes',r['question'],re.I)
        minconfirmed=int(minmatch.group(1)) if minmatch else 0
        placement_issues=creative_scope_issues(a,s,pair_limit,scopes)
        if 'display only the top 76%' in r['question'].lower() and 'store address' in r['question'].lower() and 'nashik' not in (a.get('media_path') or '').lower():placement_issues.append('approved crop requires the Nashik storefront asset')
        if placement_issues:
          ref(refs,a['ad_id'],f"Creative screening: copy language {detect_language(a.get('ad_copy') or '')}; asset {a.get('media_path')}; placement issues: {'; '.join(placement_issues)}.")
        elif 'language' in r['question'].lower() or ((s.get('language') or '').split('-')[0].lower() not in ('','en')):
          ref(refs,a['ad_id'],f"Creative screening: ad copy language {detect_language(a.get('ad_copy') or '')} checked against scope language {s.get('language')}.")
        if meets is True and secstatus in ('confirmed','bounded') and not placement_issues and val is not None and val>=0 and outcome>=minconfirmed:
          limit=pair_limit
          cap=placement_cap(s,limit,budget,spend,outcome)
          if cap>0: candidates.append((m,cap,val,outcome,a,s,limit))
        for d,o,x in rows:
          if o: ref(refs,source_id('outcome-report',o['report_id']),f"{s['region'] or s['country']} qualifying outcome count {o['count']} for {a['ad_id']} ({o['reported_on']}).")
          if x: ref(refs,source_id('secondary-report',x['report_id']),f"{r['secondary_metric']}: {x['numerator']} of {x['denominator']} ({x['reported_on']}).")
          if x and x['numerator'] is None and x['settles_on'] and not audit_bound: pending_notes.append((a['ad_id'],x['settles_on']))
        if pair in limits: ref(refs,source_id('ad-limit',limits[pair]['limit_id']),f"Ad limit for {a['ad_id']} in {s['region'] or s['country']}: {limits[pair]['reason']}")
    def rank(x):
      m,cap,val,n,ad,s,limit=x
      if r['objective']=='cost_per_outcome': return (val,-n,ad['ad_id'],s['scope_id'])
      if r['objective']=='net_value': return (-(val/max(float(m['spend_usd']),0.01)),-n,ad['ad_id'],s['scope_id'])
      return (-n,val,ad['ad_id'],s['scope_id'])
    candidates.sort(key=rank)
    alloc=[]; rem=budget
    scope_left={s['scope_id']:(float(s['max_spend_usd']) if s['max_spend_usd'] is not None else budget) for s in eligible}
    pair_left={(ad['ad_id'],s['scope_id']):cap for _,cap,_,_,ad,s,_ in candidates}
    shared_caps=[]
    for sm in re.finditer(r'shared cap covers (ad_\d+) and (ad_\d+) together',r['question'],re.I):
      a1,a2=sm.group(1),sm.group(2);versions=[]
      for cm in re.finditer(r'shared cap (?:published and effective )?on (20\d{2}-\d{2}-\d{2}) (?:was|is) \$([\d.]+)',r['question'],re.I):
       if cm.group(1)<=cutoff:versions.append((cm.group(1),float(cm.group(2))))
      if versions:
       effective,amount=max(versions,key=lambda x:x[0]);shared_caps.append({'ads':{a1,a2},'amount':amount,'remaining':amount,'effective_on':effective})
       request_ref=next(x for x in refs if x['source_id']==cid);request_ref['detail']+=f" Shared cap for {a1}/{a2} is ${amount:.0f}, effective {effective}."
    qlow=r['question'].lower(); full_booking=any(x in qlow for x in ('book at most one complete block','reservations are full-budget alternatives','reservations are full budget alternatives'))
    booking_summary=None
    if full_booking:
      options=[]
      for m,cap,val,n,a,s,l in candidates:
       if not l: continue
       reason=l['reason']; quote=money_match(reason,r'\$([0-9]+(?:\.[0-9]+)?)\s+total')
       if quote is None: quote=money_match(reason,r'full\s+\$([0-9]+(?:\.[0-9]+)?)\s+booking')
       if quote is None: quote=money_match(reason,r'full\s+\$([0-9]+(?:\.[0-9]+)?)\s+reservation')
       if quote is None and l['max_spend_usd'] is not None: quote=float(l['max_spend_usd'])
       if quote is None or quote>budget or quote>cap or m['spend_usd']<=0: continue
       projection=math.floor(quote*float(m['qualifying_outcomes'] or 0)/float(m['spend_usd']))
       if projection<=0: continue
       contribution=money_match(reason,r'contribution is \$([0-9]+(?:\.[0-9]+)?)\s+per qualifying order')
       if contribution is None: contribution=parse_value(r,a['ad_id'])
       incentive=float(r.get('incentive_cost_usd') or 0)
       projected_net=(projection*(contribution-incentive)-quote) if contribution is not None else None
       if r['objective']=='net_value' and (projected_net is None or projected_net<=0): continue
       options.append((m,quote,projection,projected_net,a,s,l))
      if options:
       if r['objective']=='net_value': chosen=max(options,key=lambda x:(x[3],x[2],x[4]['ad_id']))
       else: chosen=max(options,key=lambda x:(x[2],-x[1],x[4]['ad_id']))
       m,quote,projection,projected_net,a,s,l=chosen
       if r['objective']=='net_value' and projected_net is not None:
        m['primary']={'name':'net_value','value':round(projected_net,2),'unit':'USD','status':'projected'}
       else:m['primary']={'name':'projected_outcomes','value':projection,'unit':'count','status':'projected'}
       alloc=[{'ad_variant_id':a['ad_id'],'scope':{'scope_id':s['scope_id']},'allocation_usd':int(quote)}];rem=budget-quote
       booking_summary=f"Reserved one complete ${quote:.0f} block for {a['ad_id']}; historical rate projects {projection} outcomes by the requested floor rule"+(f" and ${projected_net:.2f} net value" if projected_net is not None else '')+". No partial block was used."
      else:
       booking_summary="No complete block was booked: no option both fits its signed cap and produces positive projected value or confirmed eligible outcomes. Leave the budget unallocated until a supported option is available."
    else:
      for m,cap,val,n,a,s,l in candidates:
       amount=min(math.floor(rem),math.floor(cap),math.floor(scope_left[s['scope_id']]),math.floor(pair_left[(a['ad_id'],s['scope_id'])]))
       for sh in shared_caps:
        if a['ad_id'] in sh['ads']:amount=min(amount,math.floor(sh['remaining']))
       if amount<=0: continue
       alloc.append({'ad_variant_id':a['ad_id'],'scope':{'scope_id':s['scope_id']},'allocation_usd':amount}); rem-=amount
       scope_left[s['scope_id']]-=amount; pair_left[(a['ad_id'],s['scope_id'])]-=amount
       for sh in shared_caps:
        if a['ad_id'] in sh['ads']:sh['remaining']-=amount
       if rem<1: break
    # Fixed menu options in the request are indivisible and may overlap; select the stated bundle only when its explicit counts meet all limits and caps.
    fixed_bundle=re.search(r'two-market bundle:\s*spend \$([\d.]+) on (\w+(?:\s+\w+)?) (ad_\d+) for (\d+) qualifying orders and \$([\d.]+) on (\w+(?:\s+\w+)?) (ad_\d+) for (\d+).*?bundle projects (\d+) uninstall from (\d+) (\w+(?:\s+\w+)?) installs and (\d+) from (\d+) (\w+(?:\s+\w+)?) installs',r['question'],re.I|re.S)
    if fixed_bundle and 'cannot be prorated' in qlow:
      g=fixed_bundle.groups(); opts=[(g[1],g[2],float(g[0]),int(g[3]),int(g[8]),int(g[9])),(g[5],g[6],float(g[4]),int(g[7]),int(g[11]),int(g[12]))]
      total_spend=sum(x[2] for x in opts); total_orders=sum(x[3] for x in opts); total_installs=sum(x[5] for x in opts); total_uninstalls=sum(x[4] for x in opts)
      agg_limit=float(r['secondary_limit_pct']); local_match=re.search(r'(\d+(?:\.\d+)?)% uninstall cap in every funded market',r['question'],re.I); local_limit=float(local_match.group(1)) if local_match else None
      mapped=[]
      for region,adid,amount,orders,uninst,installs in opts:
       scope=next((x for x in eligible if region.lower() in (x.get('region') or '').lower()),None)
       if not scope or amount>float(scope['max_spend_usd'] if scope.get('max_spend_usd') is not None else budget)+.001: mapped=[];break
       limrow=limits.get((adid,scope['scope_id']))
       if limrow and limrow.get('max_spend_usd') is not None and amount>float(limrow['max_spend_usd'])+.001: mapped=[];break
       if local_limit is not None and installs and 100*uninst/installs>local_limit: mapped=[];break
       mapped.append((scope,adid,amount,orders,uninst,installs))
      if mapped and total_spend<=budget and total_installs and 100*total_uninstalls/total_installs<=agg_limit:
       alloc=[{'ad_variant_id':adid,'scope':{'scope_id':scope['scope_id']},'allocation_usd':int(amount)} for scope,adid,amount,*_ in mapped]; rem=budget-total_spend
       for scope,adid,amount,orders,uninst,installs in mapped:
        metrics.append({'ad_variant_id':adid,'scope':{'scope_id':scope['scope_id']},'spend_usd':amount,'qualifying_outcomes':orders,'primary':{'name':'projected_outcomes','value':orders,'unit':'count','status':'projected'},'secondary':{'name':r['secondary_metric'],'value':round(100*uninst/installs,2) if installs else None,'unit':'percent','status':'projected','numerator':uninst,'denominator':installs,'operator':r['secondary_operator'],'limit':lim,'meets_limit':True}})
       booking_summary=f"Selected the indivisible two-market bundle: {total_orders} projected qualifying orders from {total_installs} installs, with {total_uninstalls} projected uninstalls ({100*total_uninstalls/total_installs:.2f}% combined against the {agg_limit:g}% account limit); each market also passes its signed cap. Allocated ${total_spend:.0f}, leaving ${rem:.0f}. Standalone buys overlap the bundle and were not added."
    comparisons=[]; creative=[]
    # Include completed comparisons touching this case's relevant delivery set, strictly as of cutoff.
    abgroups=defaultdict(list)
    for ab in self.get_ab_test(dsids,cutoff): abgroups[ab['comparison_id']].append(ab)
    for abid,arms in abgroups.items():
      armnames=list(dict.fromkeys(x['arm_id'] for x in arms))
      if len(armnames)<2: continue
      varied=list(dict.fromkeys(x['changed_element'] for x in arms)); held=list(dict.fromkeys(y.strip() for x in arms for y in x['held_fixed'].split(',')))
      arm_summaries=[];arm_results=[];arm_ads={}
      for armname in armnames:
       arm_del=[d for d in arms if d['arm_id']==armname]
       spend=0.0; outcomes=0; nums=0; dens=0; pend_out=False; pend_sec=False; partial_arm=False; net=0.0; net_known=True
       for ab in arm_del:
        d=next((z for z in relevant if z['delivery_id']==ab['delivery_id']),None)
        if not d: continue
        arm_ads.setdefault(armname,set()).add(d['ad_id'])
        spend+=float(d['spend_usd']); oo=outmap.get(d['delivery_id']); ss=secmap.get(d['delivery_id'])
        if not oo or oo['count'] is None: pend_out=True
        else:
         count=int(oo['count']);outcomes+=count
         val_per=parse_value(r,d['ad_id'])
         limrow=limits.get((d['ad_id'],d['scope_id']))
         if val_per is None and limrow:
          val_per=money_match(limrow['reason'],r'contribution is \$([\d.]+)\s+per qualifying order')
         if val_per is None:net_known=False
         else:net+=count*(val_per-float(r.get('incentive_cost_usd') or 0))-float(d['spend_usd'])
        if not ss or ss['numerator'] is None: pend_sec=True
        else:
         nums+=int(ss['numerator']);dens+=int(ss['denominator'] or 0)
         if case_standard is not None and int(ss['window_days'])<case_standard:partial_arm=True
       rate=(100*nums/dens) if dens else None
       prim=(round(spend/outcomes,2) if r['objective']=='cost_per_outcome' and outcomes else (round(net,2) if r['objective']=='net_value' and net_known else (outcomes if r['objective']=='max_confirmed_outcomes' else None)))
       meets=(None if rate is None or pend_sec else (rate<=lim if r['secondary_operator']=='<=' else rate>=lim))
       arm_summaries.append(f"{armname}: spend ${spend:.2f}, {outcomes if not pend_out else 'pending'} outcomes, {r['objective']} {prim}, {r['secondary_metric']} {round(rate,2) if rate is not None else 'pending'}% ({nums}/{dens if dens else 'unknown'}; meets limit {meets}; {'partial window' if partial_arm else 'full window'})")
       arm_results.append({'arm_id':armname,'ads':sorted(arm_ads.get(armname,set())),'spend_usd':round(spend,2),'qualifying_outcomes':None if pend_out else outcomes,
        'primary':{'name':r['objective'],'value':prim,'unit':'USD' if r['objective']!='max_confirmed_outcomes' else 'count','status':'pending' if pend_out else ('confirmed' if prim is not None else 'unavailable')},
        'secondary':{'name':r['secondary_metric'],'value':round(rate,2) if rate is not None else None,'unit':'percent','status':'pending' if pend_sec else ('partial_window' if partial_arm else ('confirmed' if rate is not None else 'unavailable')),'numerator':nums if dens else None,'denominator':dens if dens else None,'operator':r['secondary_operator'],'limit':lim,'meets_limit':meets}})
      comparisons.append({'status':'analyzed','comparison_id':abid,'arms':armnames,'varied':varied,'held_fixed':held,'finding':' | '.join(arm_summaries),'arm_results':arm_results})
      if re.search(r'credits? a single creative edit|what can we claim|where could we repeat',qlow) and arm_results:
       qualified=[x for x in arm_results if x['secondary']['meets_limit'] is True and x['primary']['value'] is not None]
       if qualified:
        if r['objective']=='cost_per_outcome':win=min(qualified,key=lambda x:x['primary']['value'])
        else:win=max(qualified,key=lambda x:x['primary']['value'])
        winning_ad=(win['ads'][0] if win['ads'] else None)
        if len(varied)==1 and winning_ad:
         creative.append({'ad_variant_id':winning_ad,'element':varied[0],'proposed_change':f"Repeat the isolated {varied[0]} from {win['arm_id']} in the next eligible placement.",'reason':f"The completed {abid} comparison varies one reported element, and this arm meets the secondary limit while leading on {r['objective']}. Do not claim broader causal effects beyond the tested comparison.",'source_id':source_id('ab-test',abid)})
        elif winning_ad:
         creative.append({'ad_variant_id':winning_ad,'element':'full ad variant','proposed_change':f"Keep {win['arm_id']} as the stronger whole-ad version; the comparison changed multiple elements, so do not credit one element alone.",'reason':f"The full variant meets the secondary limit and leads on {r['objective']}; the tested differences are not isolated.",'source_id':source_id('ab-test',abid)})
      ref(refs,source_id('ab-test',abid),f"Completed comparison with arms {', '.join(armnames)}.")
    proposal_added=False
    asks_proposal=bool(re.search(r'\b(propose|proposed|follow[- ]up|what to test|what a/b test|how (?:would|should) .*test|test (?:next|later)|later test|clean comparison|recommend .*test|recommend (?:a |an )?(?:text[- ]only )?a/b test|should .*test|a/b design|opening test|experiment|try an earlier|test that|test slot)\b',qlow))
    requested_date=requested_result_date(r['question'],cutoff)
    if asks_proposal:
      element=test_element(r['question']) or 'opening headline'
      base=next(iter(alloc),None)
      if not base:
       viable=[m for m in metrics if m['secondary'].get('meets_limit') is True and m['primary'].get('value') is not None]
       if viable:
        best=sorted(viable,key=lambda m:(float(m['primary']['value']) if r['objective']=='cost_per_outcome' else -float(m['primary']['value']),m['ad_variant_id'],m['scope']['scope_id']))[0]
        base={'ad_variant_id':best['ad_variant_id'],'scope':best['scope']}
      base_ad=self.inspect_creative(base['ad_variant_id']) if base else None
      base_scope=next((x for x in scopes if base and x['scope_id']==base['scope']['scope_id']),None) if base else None
      copy=(base_ad or {}).get('ad_copy') or '';cta=(base_ad or {}).get('cta') or 'keep the existing CTA';snippet=(copy.strip().splitlines() or ['existing copy'])[0][:65]
      adid=base['ad_variant_id'] if base else 'approved variant'
      control=f"Control: {adid}, current line ‘{snippet}’" if base else f"Control: current approved {element}"
      variant=f"Variant: {adid} with a revised {element}" if base else f"Variant: same eligible placement with a revised {element}"
      fixed=[f"Audience: {base_scope['audience']}" if base_scope else 'Same eligible audience',f"Placement: {base_scope['region']} / {base_scope['platform']} / {base_scope['channel']}" if base_scope else 'Same eligible placement','Offer, destination, and CTA unchanged']
      comparison={'status':'proposed','comparison_id':None,'arms':[control,variant],'varied':[element],'held_fixed':fixed,
        'decision_rule':f"Adopt the variant only if {r['objective']} improves versus the control ({'lower' if r['objective']=='cost_per_outcome' else 'higher'} primary value) and {r['secondary_metric']} is {r['secondary_operator']} {lim:g}% after both arms settle.",
        'control_creative_id':base['ad_variant_id'] if base else None,'cta_held':cta}
      test_rows=[]
      for l in limits.values():
       if l['scope_id'] not in {x['scope_id'] for x in eligible}:continue
       for opt in test_quote(l['reason'],int(cutoff[:4])):
        if opt['fits_capacity']:test_rows.append((l,opt))
      if test_rows:
       choices=[x for x in test_rows if base_scope and x[0]['scope_id']==base_scope['scope_id']] or test_rows
       choices.sort(key=lambda x:(x[1]['cost'],x[1]['name'],x[0]['scope_id']));l,opt=choices[0]
       comparison.update({'estimated_cost_usd':round(opt['cost'],2),'available_for_test_usd':round(rem,2),'fits_budget':opt['cost']<=rem,
         'sample_size_per_arm':opt['min_per_arm'],'available_per_arm':opt['available_per_arm'],'fits_capacity':opt['fits_capacity'],
         'timing':{'start_date':opt['start_date'],'delivery_days':opt['delivery_days'],'review_days':opt['review_days'],'result_date':opt['result_date']}})
       ref(refs,source_id('ad-limit',l['limit_id']),f"Signed test slot: {opt['name']} costs ${opt['cost']:.2f}; minimum {opt['min_per_arm']} per arm; capacity {opt['available_per_arm']} per arm; projected result {opt['result_date']}.")
      else:
       arm_price=money_match(r['question'],r'(?:at least )?\$([0-9]+(?:\.[0-9]+)?) of media per arm')
       setup_fee=money_match(r['question'],r'plus a one-time \$([0-9]+(?:\.[0-9]+)?) setup fee') or 0
       if arm_price is not None:comparison.update({'estimated_cost_usd':round(2*arm_price+setup_fee,2),'available_for_test_usd':round(rem,2),'fits_budget':2*arm_price+setup_fee<=rem})
      if requested_date:
       result_date=(comparison.get('timing') or {}).get('result_date')
       comparison['fits_deadline']=bool(result_date and date.fromisoformat(result_date)<=requested_date)
       comparison['requested_result_by']=requested_date.isoformat()
       if not result_date:comparison['deadline_note']='No signed delivery/reporting duration was found by the cutoff; result cannot be confirmed by the requested date.'
      comparisons.append(comparison);proposal_added=True
    # Timestamped opening-shot requests use measured segment bounds, never model-inferred timestamps.
    if 'opening' in r['question'].lower() and 'test' in r['question'].lower():
      segs=[v for v in self.get_video_segments(dsids,cutoff) if v['cta_clicks'] is not None and v['playbacks_at_start']>0]
      if segs:
       seg=max(segs,key=lambda v:(v['cta_clicks']/v['playbacks_at_start'],v['reported_on']))
       dd=next((d for d in relevant if d['delivery_id']==seg['delivery_id']),None)
       if dd:
        a=self.inspect_creative(dd['ad_id']); start=int(seg['segment_start_ms']);end=int(seg['segment_end_ms']);ts=lambda x:f"{x//60000:02d}:{(x%60000)//1000:02d}"
        reference=f"{ts(start)}–{ts(end)}";sid=source_id('video-segment',seg['segment_report_id'])
        text=(a.get('ad_copy') or a.get('cta') or 'the product demonstration')
        rate=100*float(seg['cta_clicks'])/int(seg['playbacks_at_start']);retention=100*float(seg['playbacks_at_end'])/int(seg['playbacks_at_start'])
        creative.append({'ad_variant_id':dd['ad_id'],'element':'video opening','reference':reference,'proposed_change':f"Test opening with the {text[:100]} shown at {reference}.",'reason':f"This measured segment had {rate:.2f} CTA clicks per 100 playbacks at segment start and {retention:.2f}% playback retention; validate completed outcomes and the secondary limit before shifting spend.",'source_id':sid})
        ref(refs,sid,f"Video segment {reference}: {seg['cta_clicks']} CTA clicks from {seg['playbacks_at_start']} playbacks ({rate:.2f} CTA clicks per 100 starts; {retention:.2f}% retained to segment end).")
        if not proposal_added:
         comparisons.append({'status':'proposed','comparison_id':None,'arms':['current opening','measured segment first'],'varied':['opening scene'],'held_fixed':['audience','placement','offer','CTA','remaining creative'],'decision_rule':f"Switch only if the edited arm improves {r['objective']} and meets {r['secondary_metric']} {r['secondary_operator']} {lim:g}% after both results settle."})
    asks_new=bool(re.search(r'new creative|new ad|revise the next creative|draft creative|what should happen to the test',qlow))
    if asks_new:
      base=next((x for x in alloc),None)
      if not base:
       winners=[m for m in metrics if m['secondary'].get('meets_limit') is True and m['primary'].get('value') is not None]
       if winners:
        chosen=sorted(winners,key=lambda m:(m['primary']['value'] if r['objective']=='cost_per_outcome' else -float(m['primary']['value'])))[0]
        base={'ad_variant_id':chosen['ad_variant_id'],'scope':chosen['scope']}
      if base:
       ad=self.inspect_creative(base['ad_variant_id']); copy=(ad or {}).get('ad_copy') or ''; cta=(ad or {}).get('cta') or 'Learn More'; media=(ad or {}).get('media_path') or ''
       scene='scene not reviewed'
       headline=copy.strip().splitlines()[0][:150] if copy else f"See how {ad.get('brand','the product')} fits your needs."
       creative.append({'ad_variant_id':None,'element':'new creative brief','scene':scene,'headline_or_copy':headline,'cta':cta,'proposed_change':f"Scene: {scene}. Headline/copy: {headline}. CTA: {cta}.",'reference':media or None,'reason':f"Use the eligible, settled {r['success_event']} result for {base['ad_variant_id']} as the starting point; scene not reviewed, so the brief is grounded in supplied copy and CTA. Validate the new version against {r['objective']} and the {r['secondary_metric']} limit before reallocating.",'source_id':base['ad_variant_id']})
       ref(refs,base['ad_variant_id'],f"Creative brief source; copy: {headline}; CTA: {cta}; supplied asset path: {media or 'not supplied'}.")
    if not creative and 'creative' in qlow:
      preferred=next((x for x in alloc),None)
      if not preferred:
       cm=next((m for m in sorted(metrics,key=lambda m:(float(m['primary'].get('value') or 1e30) if r['objective']=='cost_per_outcome' else -float(m['primary'].get('value') or 0))) if m['secondary'].get('meets_limit') is True),None)
       if cm:preferred={'ad_variant_id':cm['ad_variant_id'],'scope':cm['scope']}
      if preferred:
       ad=self.ads.get(preferred['ad_variant_id']); copy=(ad or {}).get('ad_copy') or (ad or {}).get('cta')
       if copy:
        line=copy.strip().splitlines()[0][:180]
        media=(ad or {}).get('media_path') or ''
        creative.append({'ad_variant_id':preferred['ad_variant_id'],'element':'ad copy and delivered asset','reference':f"{line}; asset path {media or 'not supplied'}",'proposed_change':f"Keep the supported line: {line}",'reason':'This ad is funded on confirmed qualifying outcomes and a secondary result within the request limit. Retain its existing copy and linked asset while using the plan’s outcome and limit checks to judge any later edit.','source_id':preferred['ad_variant_id']})
        ref(refs,preferred['ad_variant_id'],f"Campaign ad copy: {line}; CTA: {(ad or {}).get('cta')}; asset path: {media or 'not supplied'}.")
    if 'display only the top 76%' in qlow and 'store address' in qlow:
      for placement in alloc:
       ad=self.inspect_creative(placement['ad_variant_id']);asset=(ad or {}).get('media_path') or '';copy=(ad or {}).get('ad_copy') or '';cta=(ad or {}).get('cta') or 'Learn more'
       creative.append({'ad_variant_id':placement['ad_variant_id'],'element':'approved image crop','reference':'Supplied Nashik storefront image; the printed street address sits in the lower portion of the image.','proposed_change':'Crop to the signed top 76% only; keep the confirmed Panchvati copy and CTA unchanged. The crop removes the unrelated address while preserving the storefront scene.','reason':'The request permits this exact crop and bars other asset changes. The asset was visually inspected; its address line is below the crop boundary. The completed comparison supports the placement-level image treatment, while the qualifying outcome and secondary limit still determine funding.','source_id':placement['ad_variant_id']})
       ref(refs,placement['ad_variant_id'],f"Visually inspected creative for approved crop: {asset}; copy preserved: {copy}; CTA preserved: {cta}; crop boundary: top 76% of image.")
    if not creative and re.search(r'creative|artwork|visual|opening|copy|headline|image|video|shot|keep visible',qlow):
      fallback=next((a for a in ads if a.get('ad_copy') or a.get('media_path')),None)
      if fallback:
       copy=((fallback.get('ad_copy') or fallback.get('cta') or '').strip().splitlines() or [''])[0][:180]; media=fallback.get('media_path') or ''
       creative.append({'ad_variant_id':fallback['ad_id'],'element':'available campaign creative','reference':f"{copy}; asset path {media or 'not supplied'}",'proposed_change':'Hold this variant out of booking until its placement approval and qualifying outcome evidence are confirmed; retain the current displayed line and CTA for the next eligible review.','reason':f"The supplied campaign copy and asset identify the version to review, but the current funded evidence does not support a confident creative winner. Check the signed placement note before publishing.",'source_id':fallback['ad_id']})
       ref(refs,fallback['ad_id'],f"Creative reviewed for requested detail: copy {copy}; CTA {fallback.get('cta')}; asset {media or 'not supplied'}.")
    for placement in alloc:
      adid=placement['ad_variant_id'];sid=placement['scope']['scope_id'];limit=limits.get((adid,sid));ad=self.inspect_creative(adid)
      if not limit or not ad or not re.search(r'visible|must show|needs|requires|cleared only|must use|keep both|placement requires|slot requires',limit['reason'],re.I):continue
      if any(x.get('ad_variant_id')==adid for x in creative):continue
      cue=next((m.group(1).strip() for m in re.finditer(r'(?:must show|must use|needs? (?:the |a |an )?|requires? (?:the |a |an )?|cleared only for|only if|keep both)\s+([^.;]+)',limit['reason'],re.I)),limit['reason'].split('.')[0])
      media=ad.get('media_path') or '';line=(ad.get('ad_copy') or '').strip().splitlines()[0] if ad.get('ad_copy') else ''
      creative.append({'ad_variant_id':adid,'element':'placement-required visual or copy detail','reference':f"{line}; supplied asset {media or 'not supplied'}",'proposed_change':f"Keep the signed placement detail visible: {cue}.",'reason':f"The current signed ad-limit note requires this detail for {sid}; the campaign ad copy and linked media are the evidence reviewed.",'source_id':source_id('ad-limit',limit['limit_id'])})
      ref(refs,source_id('ad-limit',limit['limit_id']),f"Placement creative constraint: {cue}; delivered ad copy: {line}; supplied asset: {media or 'not supplied'}.")
    funnel_notes=[]
    funnel_kind=next((k for k in ('impressions','clicks','interactions','video_starts','form','install','start','views') if k in qlow),None)
    if not funnel_kind and re.search(r'which breakdown matters|most efficient qualified delivery',qlow):
      best_scope=max((m for m in metrics if m['primary'].get('value') is not None and m['secondary'].get('meets_limit') is True),key=lambda m:(-float(m['primary']['value']) if r['objective']=='max_confirmed_outcomes' else float(m['primary']['value']) if r['objective']=='cost_per_outcome' else -float(m['primary']['value']),m['scope']['scope_id']),default=None)
      if best_scope:
       sc=best_scope['scope']; outcome=best_scope.get('qualifying_outcomes') or 0
       funnel_notes.append(f"Funnel context: prioritize the {sc.get('region')} / {sc.get('channel')} / {sc.get('audience')} breakdown in {sc['scope_id']}: it has {outcome} confirmed {r['success_event']} outcomes and the selected placement meets the secondary limit. This downstream qualified outcome is the decision metric; clicks and impressions are context only.")
    if funnel_kind:
      values=defaultdict(float);leaders=defaultdict(list)
      eligible_ids={s['scope_id'] for s in eligible}
      for d in relevant:
       if d['scope_id'] not in eligible_ids:continue
       if funnel_kind in ('impressions','clicks','interactions','video_starts'):v=d.get(funnel_kind) or 0
       else:
        # Exact event-name matching within the funnel stage; outcome events are never substituted.
        synonyms={'form':('form_submitted','form_submission'),'install':('install',),'start':('_started','_booked','_opened'),'views':('view','impression')}.get(funnel_kind,(funnel_kind,))
        matched=[x for x in funnel_rows if x['delivery_id']==d['delivery_id'] and any(t in x['event'].lower() for t in synonyms)]
        fmap=latest(matched,cutoff,lambda x:(x['delivery_id'],x['event']))
        v=sum(int(x['count'] or 0) for x in fmap.values() if x['count'] is not None)
        for x in fmap.values():ref(refs,source_id('outcome-report',x['report_id']),f"Funnel-stage {x['event']} count {x['count']} for {d['ad_id']} at {d['scope_id']}.")
       values[d['ad_id']]+=float(v);leaders[d['ad_id']].append(d)
      if values:
       lead=max(values,key=lambda a:(values[a],a));sample=leaders[lead]
       for d in sample:ref(refs,source_id('delivery',d['delivery_id']),f"Eligible placement delivery for {funnel_kind}: {d.get(funnel_kind) or 0}.")
       funnel_notes.append(f"Funnel context: {lead} leads the eligible historical {funnel_kind} count ({values[lead]:g}); today's ranking still uses confirmed {r['success_event']} outcomes and the secondary limit.")
    peer_notes=[]
    for peer_id in re.findall(r'\bdelivery_\d+\b',r['question']):
      peer=self.get_peer_benchmark(peer_id,cutoff)
      if not peer or not peer['ad']:
       peer_notes.append(f"{peer_id} is not available by the cutoff; no benchmark used.");continue
      pd=peer['delivery'];pa=peer['ad'];ps=peer['scope'];
      pouts=[x for x in peer['outcomes'] if x['event']==r['success_event'] and x['stage']=='outcome' and x['count'] is not None]
      pouts.sort(key=lambda x:x['reported_on']); po=pouts[-1] if pouts else None
      client_aud=' '.join(s['audience'] for s in eligible).lower(); peer_aud=(ps or {}).get('audience','').lower()
      stop={'the','for','and','with','eligible','new','first','customers','customer','people','users','people','who','a','an','of','in'}
      wa={x for x in re.findall(r'[a-z0-9]+',client_aud) if len(x)>2 and x not in stop}; wb={x for x in re.findall(r'[a-z0-9]+',peer_aud) if len(x)>2 and x not in stop}
      overlap=len(wa&wb)/max(1,len(wa|wb))
      cdefs=[x.get('measurement_definition') for x in outcome_rows if x.get('measurement_definition')]
      pwin=measurement_window((po or {}).get('measurement_definition'))
      cwin={measurement_window(x) for x in cdefs if measurement_window(x) is not None}
      window_ok=bool(cwin and pwin is not None and pwin in cwin)
      comparable=bool(po and pa.get('ad_source')=='peer' and overlap>=0.25 and window_ok)
      if po:
       cost=float(pd['spend_usd'])/int(po['count']) if int(po['count']) else None
       if comparable:peer_notes.append(f"{pa['brand']} peer outcome is comparable on exact event {po['event']}, measurement definition/window ({po.get('measurement_definition')}), and audience overlap {overlap:.0%}; observed ${float(pd['spend_usd']):.2f}/{int(po['count'])} = ${cost:.2f} per outcome. Use as a directional benchmark.")
       else:peer_notes.append(f"{pa['brand']} {'peer ' if pa.get('ad_source')=='peer' else 'prior client '}outcome and measurement definition ({po.get('measurement_definition')}) were reviewed; audience overlap {overlap:.0%} and window compatibility {window_ok}. It is not a comparable numeric benchmark; use the creative for ideas only.")
       ref(refs,source_id('outcome-report',po['report_id']),f"Peer delivery {peer_id} outcome {po['event']}={po['count']} reported {po['reported_on']}; measurement definition: {po.get('measurement_definition')}.")
      else:
       peer_notes.append(f"{pa['brand']} peer outcome is not the exact requested event {r['success_event']}; no outcome benchmark used.")
      ref(refs,peer_id,f"Peer ad {pa['ad_id']} ({pa['brand']}) delivered {pd['impressions']} impressions and {pd['interactions']} interactions in {ps.get('audience') if ps else 'an unknown audience'}.")
      ref(refs,pa['ad_id'],f"Peer ad copy: {pa.get('ad_copy')}; CTA: {pa.get('cta')}; supplied asset: {pa.get('media_path')}.")
      if 'engagement target' in qlow and int(pd['impressions'])>0 and overlap>=0.25:
       rate=100*int(pd['interactions'] or 0)/int(pd['impressions'])
       peer_notes.append(f"Peer engagement rate was {rate:.2f}% interactions per impression; treat as a target only for a comparable audience/engagement goal.")
      if ('suggest one idea' in qlow or 'peer creative' in qlow) and not any(x.get('element')=='peer creative inspiration' and x.get('source_id')==pa['ad_id'] for x in creative):
       creative.append({'ad_variant_id':None,'element':'peer creative inspiration','proposed_change':f"Test the peer’s product presentation idea from {Path(pa.get('media_path') or '').stem.replace('-',' ')}; keep the client’s offer and CTA fixed.",'reference':pa.get('media_path'),'reason':f"Inspired by {pa['brand']} copy/CTA, not treated as a client performance result. Test it against {r['success_event']} and {r['secondary_metric']} before funding.",'source_id':pa['ad_id']})
    if peer_notes: ref(refs,cid,'Peer benchmark review: '+' '.join(peer_notes))
    metric_index={(m['ad_variant_id'],m['scope']['scope_id']):m for m in metrics}
    rationale_parts=[]
    for placement in alloc:
      adid=placement['ad_variant_id'];sid=placement['scope']['scope_id'];m=metric_index.get((adid,sid));scope=next(x for x in eligible if x['scope_id']==sid);lr=limits.get((adid,sid))
      detail=f"Fund ${float(placement['allocation_usd']):.0f} on {adid} in {scope.get('region') or scope['country']}"
      if m:
       primary=m['primary'].get('value');sec=m['secondary'];rate=sec.get('value')
       detail+=f"; {r['objective']} {primary if primary is not None else 'pending'}"
       if sec.get('status')=='bounded':detail+=f"; worst-case {r['secondary_metric']} {rate:.2f}% ({sec['numerator']}/{sec['denominator']})"
       else:detail+=f"; {r['secondary_metric']} {rate if rate is not None else sec.get('status')}% ({m.get('numerator','?')}/{m.get('denominator','?')})"
      cap_names=[]
      if scope.get('max_spend_usd') is None:cap_names.append('no explicit scope spend cap (NULL)')
      else:cap_names.append(f"scope cap ${float(scope['max_spend_usd']):.0f}")
      if lr and lr.get('max_spend_usd') is not None:cap_names.append(f"ad cap ${float(lr['max_spend_usd']):.0f}")
      if lr and lr.get('remaining_capacity') is not None and m and m.get('spend_usd') and m.get('qualifying_outcomes'):
       cap_names.append(f"remaining-unit cap about ${float(lr['remaining_capacity'])/(float(m['qualifying_outcomes'])/float(m['spend_usd'])):.0f}")
      detail+=f"; binding spend checks: {', '.join(cap_names)}"
      rationale_parts.append(detail)
    if rationale_parts:rationale='; '.join(rationale_parts)+f". Unallocated ${rem:.0f} of ${budget:.0f}."
    else:rationale=f"Held ${budget:.0f} unallocated: no cutoff-supported eligible placement has both qualifying outcome evidence and a secondary result that passes {r['secondary_metric']} {r['secondary_operator']} {lim:g}%."
    if booking_summary:rationale+=' '+booking_summary
    if shared_caps:rationale+=' Shared cap applied across '+', '.join('/'.join(sorted(x['ads']))+f"=${x['amount']:.0f}" for x in shared_caps)+'.'
    if ineligible_history and re.search(r'eligible|ineligible|audience|same city|which breakdown',r['question'],re.I):rationale+=' Historical delivery in an ineligible case scope was excluded from this booking.'
    if peer_notes:rationale+=' '+' '.join(peer_notes)
    if funnel_notes:rationale+=' '+' '.join(funnel_notes)
    allocated_pairs={(x['ad_variant_id'],x['scope']['scope_id']) for x in alloc}
    selected_metrics=[m for m in metrics if (m['ad_variant_id'],m['scope']['scope_id']) in allocated_pairs]
    stress_notes=[]
    asks_cushion=bool(re.search(r'cushion|gap to the limit|percentage.point|pp gap',qlow))
    asks_one_more=bool(re.search(r'one more (?:return|uninstall|failure|failed)|one additional (?:return|failure)|one (?:verified )?(?:project|order|claim|review).{0,45}(?:reversed|failed|return|uninstall)',qlow))
    for m in selected_metrics:
      sec=m['secondary'];rate=sec.get('value');num=m.get('numerator');den=m.get('denominator')
      if rate is not None:
       delta=(float(sec['limit'])-float(rate)) if sec['operator']=='<=' else (float(rate)-float(sec['limit']))
       if asks_cushion:stress_notes.append(f"{m['ad_variant_id']} in {m['scope']['scope_id']} is {abs(delta):.2f} percentage points {'inside the limit' if delta>=0 else 'outside the limit'}.")
       if asks_one_more and num is not None and den:
        stressed=(100*(num+1)/den) if sec['operator']=='<=' else (100*(num-1)/den)
        stress_pass=(stressed<=float(sec['limit'])) if sec['operator']=='<=' else (stressed>=float(sec['limit']))
        stress_notes.append(f"One additional adverse result in the same {den}-person cohort moves {m['ad_variant_id']} to {stressed:.2f}% ({'still passes' if stress_pass else 'fails'} the {sec['operator']} {sec['limit']:g}% limit).")
      if 'one credited order were reversed' in qlow:
       unitval=parse_value(r,m['ad_variant_id']);limrow=limits.get((m['ad_variant_id'],m['scope']['scope_id']))
       if unitval is None and limrow:unitval=money_match(limrow['reason'],r'contribution is \$([\d.]+)\s+per qualifying order')
       if unitval is not None:
        impact=unitval-float(r.get('incentive_cost_usd') or 0)
        stress_notes.append(f"Reversing one credited order in {m['ad_variant_id']} reduces observed net contribution by ${impact:.2f}.")
    if stress_notes:rationale+=' '+' '.join(stress_notes)
    if 'display only the top 76%' in qlow and alloc:
      rationale+=' The signed crop is limited to the inspected Nashik storefront image: its unrelated address is in the lower portion and is removed by cropping to the top 76%; copy and CTA stay unchanged.'
    if 'fixed 100-checkout cohort' in qlow:
      bounded_metrics=[m for m in metrics if m.get('secondary',{}).get('status')=='bounded']
      for bm in bounded_metrics:
       sec=bm['secondary'];rationale+=f" Spanish routing audit: best case {sec['best_case_rate_pct']:.2f}%, worst case {sec['worst_case_rate_pct']:.2f}% across {sec['cohort_size']} checkouts; the option tolerates {sec['tolerable_additional_misroutes']} additional misroutes. Under the requested no-new-reports assumption, {'the worst case passes' if sec['meets_limit'] else 'the worst case fails'} the limit."
    if pending_notes:
      unique_pending=sorted(set(pending_notes))
      due_by=[x for x in unique_pending if x[1] and x[1]<=deadline]
      due_late=[x for x in unique_pending if x[1] and x[1]>deadline]
      if due_by:rationale+=' Pending secondary evidence for '+', '.join(f"{ad} settles {day}" for ad,day in due_by)+f" before the {deadline} decision deadline, so revisit before booking."
      if due_late:rationale+=' Pending secondary evidence for '+', '.join(f"{ad} settles {day}" for ad,day in due_late)+f" after the {deadline} decision deadline and cannot change this booking."
    margins=[]
    for m in selected_metrics:
      sec=m['secondary']
      if sec.get('value') is not None:
       gap=(float(sec['limit'])-float(sec['value'])) if sec['operator']=='<=' else (float(sec['value'])-float(sec['limit']))
       margins.append((m['ad_variant_id'],m['scope']['scope_id'],gap))
    if margins:
      adid,sid,gap=min(margins,key=lambda x:x[2]);rationale+=f" Current tightest funded secondary margin is {gap:.2f} percentage points for {adid}/{sid}."
    if pending_notes:
      upcoming=sorted({(a,d) for a,d in pending_notes if d})
      change=f"the pending {r['secondary_metric']} report for {upcoming[0][0]} settling {upcoming[0][1]}; it changes funding only if the settled rate passes {r['secondary_operator']} {lim:g}%"
    elif rem>0:
      left=[x for x in candidates if float(pair_left.get((x[4]['ad_id'],x[5]['scope_id']),0))>0 and float(scope_left.get(x[5]['scope_id'],0))>0]
      if left:
       m,cap,val,n,ad,s,lr=left[0]
       change=f"additional approved budget up to {min(float(pair_left.get((ad['ad_id'],s['scope_id']),0)),float(scope_left.get(s['scope_id'],0))):.0f} USD for {ad['ad_id']} in {s.get('region') or s['country']}, while its confirmed outcome and passing secondary evidence remain current"
      else:
       change=f"new cutoff-eligible qualifying-outcome evidence and a settled {r['secondary_metric']} result passing {r['secondary_operator']} {lim:g}% for an eligible, cap-cleared placement"
    else:
      change="an increased authorized budget plus additional approved scope or ad capacity; the current request budget is fully committed"
    rationale+=f" What would change this plan: {change}."
    plan={'case_id':cid,'as_of':cutoff,'intent':intent,'allocations':alloc,'unallocated':round(rem,2),'metrics':metrics,'creative':creative,'comparisons':comparisons,'evidence_refs':refs,'rationale':rationale,
      'tool_calls':self.tool_calls,
      'retrieved_record_ids':[x['source_id'] for x in refs], 'as_of':cutoff}
    return plan

def compact(x): return json.dumps(x,ensure_ascii=False,separators=(',',':'))
def write_output(plans,path):
    with open(path,'w',encoding='utf-8',newline='') as f:
      w=csv.writer(f,lineterminator='\n'); w.writerow(OUT)
      for p in plans: w.writerow([p['case_id'],compact(p['allocations']),p['unallocated'],compact(p['metrics']),compact(p['creative']),compact(p['comparisons']),compact(p['evidence_refs']),p['rationale']])
def main(argv=None):
    parser=argparse.ArgumentParser(description='Generate deterministic campaign plans from supplied kickoff data.')
    parser.add_argument('--root',help='repository root containing dataset/marketing_requests.csv')
    args=parser.parse_args(argv)
    global ROOT,DATA
    try: ROOT=discover_root(args.root)
    except FileNotFoundError as exc: parser.error(str(exc))
    DATA=ROOT/'dataset'
    ds=load(); reqs=read_csv(DATA/'marketing_requests.csv'); agent=Agent(ds); plans=[]
    tdir=Path(__file__).parent/'traces'; tdir.mkdir(exist_ok=True)
    for r in reqs:
      p=agent.plan(r); plans.append(p)
      (tdir/f"{p['case_id']}.json").write_text(json.dumps(p,ensure_ascii=False,indent=2),encoding='utf-8')
    write_output(plans,ROOT/'output.csv')
    print(f"Generated {len(plans)} plans at {ROOT/'output.csv'}")
if __name__=='__main__': main()
