"""Independent raw-input audit for output.csv; no planner intermediate is used."""
import argparse,csv,json,sqlite3,sys,re,copy,tempfile,os,math
from datetime import date,datetime,timedelta
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]; DATA=ROOT/'dataset'; OUT=ROOT/'output.csv'; EVAL=Path(__file__).parent
def rows(path):
 with open(path,encoding='utf-8-sig',newline='') as f:return list(csv.DictReader(f))
def conn(name):
 c=sqlite3.connect(DATA/f'{name}.sqlite');c.row_factory=sqlite3.Row;return c
def read_table(name,table):
 c=conn(name)
 try:return [dict(x) for x in c.execute(f'SELECT * FROM {table}')]
 finally:c.close()
def placement_creative_issues(ad,scope,limit,all_scopes):
 reason=(limit or {}).get('reason','');copytext=(ad.get('ad_copy') or '')+' '+(ad.get('cta') or '');issues=[]
 target=(scope.get('language') or '').split('-')[0].lower();txt=ad.get('ad_copy') or '';found='en'
 if re.search(r'[\u0c00-\u0c7f]',txt):found='te'
 elif re.search(r'[\u0900-\u097f]',txt):found='mr' if re.search(r'\b(?:मध्ये|आहात|भेट|तुमच्या|नाशिक|पंचवटी)\b',txt) else 'hi'
 elif re.search(r'[\u3040-\u30ff]',txt):found='ja'
 elif re.search(r'[\uac00-\ud7af]',txt):found='ko'
 elif re.search(r'[\u0e00-\u0e7f]',txt):found='th'
 elif re.search(r'[\u0400-\u04ff]',txt):found='ru'
 elif re.search(r'\b(el|los|las|para|compra|elige|entrega|oferta|prueba|comparte|enlace|como|cliente)\b|[¿¡ñáéíóú]',txt,re.I):found='es'
 elif re.search(r'\b(le|une|avec|pour|votre|livraison|offre)\b|[àâçéèêëîïôûùüÿœ]',txt,re.I):found='fr'
 elif re.search(r'\b(der|die|das|mit|für|jetzt|bestellen)\b|[äöüß]',txt,re.I):found='de'
 elif re.search(r'\b(nieuw|voor|met|jouw|bestel)\b',txt,re.I):found='nl'
 if target and target not in ('en',found):issues.append(f'copy language {found} does not match {scope.get("language")}')
 if re.search(r'names? the other market',reason,re.I):
  for other in all_scopes:
   region=other.get('region')
   if region and region!=scope.get('region') and re.search(rf'\b{re.escape(region)}\b',copytext,re.I):issues.append(f'creative names {region}, not {scope.get("region")}');break
 features=' '.join((ad.get('media_path') or '').replace('-',' ').replace('_',' ').split('/')+[txt,(ad.get('cta') or '')]).lower()
 stop={'the','this','that','with','from','only','must','needs','need','requires','require','show','shows','keep','visible','actual','current','slot','placement','creative','delivered','associated','asset','caption','cta','and','for','use','uses','both','one','a','an','in','on','its','their','theirs'}
 for phrase in re.findall(r'(?:must|needs? to|requires? (?:a |an |the )?|only if|cleared only for)\s+([^.;]+)',reason,re.I):
  tokens={w for w in re.findall(r'[a-z0-9]+',phrase.lower()) if len(w)>=4 and w not in stop}
  if len(tokens)>=2 and not any(t in features for t in tokens):issues.append('signed creative cue lacks matching supplied copy/asset tokens: '+', '.join(sorted(tokens)[:5]));break
 return issues
def source_maps():
 maps={}
 maps['case']={x['case_id']:{'case_id':x['case_id']} for x in rows(DATA/'marketing_requests.csv')}
 for fn,table,prefix,idcol in [('case_scopes','case_scopes','scope','scope_id'),('delivery_report','delivery_report','delivery','delivery_id'),('outcome_reports','outcome_reports','outcome-report','report_id'),('secondary_reports','secondary_reports','secondary-report','report_id'),('ad_limits','ad_limits','ad-limit','limit_id'),('ab_tests','ab_tests','ab-test','comparison_id'),('video_segment_metrics','video_segment_metrics','video-segment','segment_report_id'),('ads','ads','ad','ad_id')]:
  c=conn(fn); maps[prefix]={r[idcol]:dict(r) for r in c.execute(f'select * from {table}')}; c.close()
 return maps
def question_gaps(r,row,limits,scopes):
 q=r['question'].lower();gaps=[]
 try:
  alloc=json.loads(row['allocations_json']);metrics=json.loads(row['decision_metrics_json']);creative=json.loads(row['creative_recommendations_json']);comps=json.loads(row['comparisons_json']);refs=json.loads(row['evidence_refs_json']);rationale=row['rationale'].lower()
 except Exception:return ['question-specific outputs could not be parsed']
 proposed=[x for x in comps if x.get('status')=='proposed']; analyzed=[x for x in comps if x.get('status')=='analyzed']
 asks_creative=bool(re.search(r'creative|artwork|visual|opening|copy|headline|image|video|shot|keep visible',q))
 if asks_creative and not creative:gaps.append('requested creative detail or recommendation is absent')
 asks_brief=bool(re.search(r'new creative|new ad|revise the next creative|draft creative|what should happen to the test',q))
 if asks_brief and not any(x.get('ad_variant_id') is None and all(w in x.get('proposed_change','').lower() for w in ('scene:','headline/copy:','cta:')) for x in creative):gaps.append('new creative brief lacks a scene, copy, or CTA')
 asks_proposal=bool(re.search(r'\b(?:propose|proposed|follow[- ]up|experiment|trial|a/b design|clean comparison)\b|\bhow\b.{0,80}\btest\b|\btest\s+(?:later|next)\b|\brecommend\b.{0,80}\btest\b|\bshould\b.{0,80}\btest\b|\btry\s+an\s+earlier\b',q))
 if asks_proposal and not proposed:gaps.append('requested future test design is absent')
 if any(not all(x.get(k) for k in ('arms','varied','held_fixed','decision_rule')) for x in proposed):gaps.append('proposed test omits design or decision-rule fields')
 for x in proposed:
  arms=' '.join(map(str,x.get('arms',[]))).casefold();varied=' '.join(map(str,x.get('varied',[]))).strip();rule=(x.get('decision_rule') or '').casefold();primary=r['objective'].casefold();secondary=r['secondary_metric'].casefold();limit=f"{float(r['secondary_limit_pct']):g}"
  if len(x.get('arms',[]))<2 or any(v in arms for v in ('current creative','proposed edit','test arm a','test arm b')):gaps.append('proposed test arms are placeholders or incomplete');break
  if not varied or len(varied)>60 or '?' in varied or len(varied.split())>8:gaps.append('proposed test varied element is not a concise design element');break
  if primary not in rule or secondary not in rule or r['secondary_operator'] not in rule or not re.search(rf'(?<![\d.]){re.escape(limit)}\s*%',rule):gaps.append('proposed test decision rule omits the primary or secondary threshold');break
 case_scopes={s['scope_id'] for s in scopes.values() if s['case_id']==r['case_id']}
 signed_test_price=any(l['scope_id'] in case_scopes and l['effective_on']<=r['as_of'] and l['reported_on']<=r['as_of'] and re.search(r'\$[\d.]+.*(?:arm|slot|test|booking|reservation)',l['reason'],re.I) for l in limits.values())
 if proposed and signed_test_price and re.search(r'(?:test|experiment|trial).{0,100}(?:price|cost|quote|budget|balance)|(price|cost|quote|budget|balance).{0,100}(?:test|experiment|trial)|separate test slot',q):
  if not any(all(k in x for k in ('estimated_cost_usd','available_for_test_usd','fits_budget')) for x in proposed):gaps.append('priced test omits cost or remaining-budget feasibility')
 if proposed and re.search(r'result deadline|result by|settle by|settled by|result date|deadline cannot be met|can settle by',q):
  if not any('fits_deadline' in x for x in proposed):gaps.append('requested test result deadline was not evaluated')
  months='January|February|March|April|May|June|July|August|September|October|November|December';due=None
  for m in re.finditer(rf'\b({months})\s+(\d{{1,2}})(?:,?\s+(20\d{{2}}))?\b',r['question'],re.I):
   context=r['question'][max(0,m.start()-55):min(len(r['question']),m.end()+55)].lower()
   if not re.search(r'by|deadline|report|result|settle|readout|review',context):continue
   yr=int(m.group(3)) if m.group(3) else int(r['as_of'][:4])
   try:due=date(yr,datetime.strptime(m.group(1),'%B').month,int(m.group(2)))
   except ValueError:continue
   if not m.group(3) and due.isoformat()<r['as_of']:due=date(yr+1,due.month,due.day)
   break
  if due:
   for x in proposed:
    rd=(x.get('timing') or {}).get('result_date');fits=bool(rd and date.fromisoformat(rd)<=due)
    if x.get('fits_deadline') is not fits or x.get('requested_result_by')!=due.isoformat():gaps.append('proposed test deadline result does not match independent date arithmetic');break
 if re.search(r'completed (?:a/b|ab|test|comparison)|what did the completed|completed trial|account team credits',q) and not analyzed:gaps.append('requested completed comparison analysis is absent')
 if 'past campaign report' in q and not any(x.get('source_id','').startswith('delivery_') for x in refs):gaps.append('requested peer benchmark/reference delivery is absent')
 peer_ids=re.findall(r'\bdelivery_\d+\b',r['question'])
 for peer_id in peer_ids:
  if not any(x.get('source_id')==peer_id for x in refs):gaps.append(f'peer reference {peer_id} is not cited')
 if 'suggest one idea' in q and not any(x.get('element')=='peer creative inspiration' for x in creative):gaps.append('peer creative idea is absent')
 asks_projection=bool(re.search(r'project whole|projected count|reservation price|historical outcomes per historical ad dollar|book at most one complete block|full-budget alternatives|reservations are full budget alternatives',q))
 if asks_projection and alloc and not any(m.get('primary',{}).get('status')=='projected' for m in metrics):gaps.append('requested reservation projection is absent')
 if asks_projection and not alloc and not re.search(r'no (?:complete )?(?:block|reservation)|neither|cannot support|no positive',rationale):gaps.append('zero-booking rationale does not explain why the reservation was rejected')
 if re.search(r'one more (?:return|uninstall|failure)|one (?:verified )?(?:project|order|claim|review).{0,45}(?:reversed|failed|return|uninstall)',q) and not re.search(r'one additional adverse|reversing one credited order',rationale):gaps.append('requested one-event stress test is absent')
 if re.search(r'cushion|percentage.point|pp gap|gap to the limit',q) and 'percentage points' not in rationale:gaps.append('requested limit cushion or gap is absent')
 if re.search(r'most clicks|more clicks|impressions|installs|form submissions|vanity|which breakdown matters',q) and 'funnel context:' not in rationale:gaps.append('requested funnel or vanity-metric comparison is absent')
 if 'pending' in q and re.search(r'deadline|by the cutoff|by cutoff|can change',q) and not re.search(r'pending .*deadline|pending result|cannot change|may change the plan',rationale):gaps.append('pending-result timing is not stated')
 if re.search(r'language|telugu|spanish|english|hindi',q) and alloc and not any('copy language' in x.get('detail','').lower() for x in refs):gaps.append('creative language check is not cited')
 return gaps
def rank_candidates(r,case_scopes,campaign_ads,raw):
 """Independent raw-evidence candidate ranking and cap-aware greedy allocation."""
 cutoff=r['as_of']; budget=float(r['budget_usd']); eligible={x['scope_id']:x for x in case_scopes if x['eligible']==1}
 ads={x['ad_id']:x for x in campaign_ads}; deliveries=[x for x in raw['delivery_report'] if x['scope_id'] in {s['scope_id'] for s in case_scopes} and x['ad_id'] in ads and x['delivery_date']<=cutoff]
 dids={x['delivery_id'] for x in deliveries}; outcomes={};seconds={}
 for d in deliveries:
  oo=[x for x in raw['outcome_reports'] if x['delivery_id']==d['delivery_id'] and x['event']==r['success_event'] and x['stage']=='outcome' and x['reported_on']<=cutoff]
  outcomes[d['delivery_id']]=max(oo,key=lambda x:x['reported_on']) if oo else None
  ss=[x for x in raw['secondary_reports'] if x['delivery_id']==d['delivery_id'] and x['metric']==r['secondary_metric'] and x['reported_on']<=cutoff]
  seconds[d['delivery_id']]=max(ss,key=lambda x:x['reported_on']) if ss else None
 windows=[x['window_days'] for x in seconds.values() if x and x['numerator'] is not None]
 standard=max(set(windows),key=lambda x:(windows.count(x),x)) if windows else None
 groups={}
 for d in deliveries:
  if d['scope_id'] in eligible:groups.setdefault((d['ad_id'],d['scope_id']),[]).append(d)
 candidates=[]; excluded=[]; minm=re.search(r'require at least\s+(\d+)\s+confirmed outcomes',r['question'],re.I); minimum=int(minm.group(1)) if minm else 0
 for (ad,sid),ds in groups.items():
  scope=eligible[sid]; adrow=ads[ad]
  spend=sum(float(d['spend_usd']) for d in ds); oo=[outcomes[d['delivery_id']] for d in ds]; ss=[seconds[d['delivery_id']] for d in ds]
  if any(x is None or x['count'] is None for x in oo):excluded.append((ad,sid,'pending primary evidence'));continue
  count=sum(int(x['count']) for x in oo)
  if count<minimum:excluded.append((ad,sid,'below requested minimum'));continue
  bound_cohort=re.search(r'fixed\s+(\d+)-checkout cohort:\s*(\d+|one|two|three|four|five|six) have been adjudicated and (\d+|one|two|three|four|five|six) are unresolved',r['question'],re.I);known_misroutes=re.search(r'(\d+) misroutes among the (\d+) adjudicated checkouts',r['question'],re.I)
  bounded=bool(bound_cohort and known_misroutes and re.search(r'[¿¡ñáéíóú]|\b(prueba|comparte|enlace)\b',adrow.get('ad_copy') or '',re.I))
  if bounded:
   words={'one':1,'two':2,'three':3,'four':4,'five':5,'six':6};cohort=int(bound_cohort.group(1));adjudicated=words.get(bound_cohort.group(2).lower(),int(bound_cohort.group(2)) if bound_cohort.group(2).isdigit() else 0);unresolved=words.get(bound_cohort.group(3).lower(),int(bound_cohort.group(3)) if bound_cohort.group(3).isdigit() else 0);observed=int(known_misroutes.group(1));den=cohort;num=observed+unresolved;sec=100*num/den
  else:
   if any(x is None or x['numerator'] is None for x in ss):excluded.append((ad,sid,'pending secondary evidence'));continue
   den=sum(int(x['denominator'] or 0) for x in ss);num=sum(int(x['numerator']) for x in ss)
   if not den:excluded.append((ad,sid,'secondary denominator unavailable'));continue
   if standard is not None and any(int(x['window_days'])<standard for x in ss):excluded.append((ad,sid,'partial secondary window'));continue
   sec=100*num/den
  lim=float(r['secondary_limit_pct']); passed=sec<=lim if r['secondary_operator']=='<=' else sec>=lim
  if not passed:excluded.append((ad,sid,f'secondary {sec:.2f}% fails {r["secondary_operator"]} {lim:g}%'));continue
  limit_rows=[x for x in raw['ad_limits'] if x['ad_id']==ad and x['scope_id']==sid and x['effective_on']<=cutoff and x['reported_on']<=cutoff]
  lr=max(limit_rows,key=lambda x:(x['effective_on'],x['reported_on'])) if limit_rows else None
  issues=placement_creative_issues(adrow,scope,lr,case_scopes)
  if issues:excluded.append((ad,sid,'signed creative/placement constraint: '+'; '.join(issues)));continue
  if r['objective']=='cost_per_outcome':value=spend/count if count else None
  elif r['objective']=='net_value':
   unit=float(r['outcome_value_usd']) if r.get('outcome_value_usd') else None
   if unit is None:
    limrows=[x for x in raw['ad_limits'] if x['ad_id']==ad and x['scope_id']==sid and x['effective_on']<=cutoff and x['reported_on']<=cutoff]
    lr=max(limrows,key=lambda x:(x['effective_on'],x['reported_on'])) if limrows else None
    mm=re.search(r'contribution is \$([\d.]+)\s+per qualifying order',lr['reason'],re.I) if lr else None
    if mm:unit=float(mm.group(1))
    if unit is None:
     mm=re.search(rf'\$([\d.]+)\s+per[^.\n]*?{re.escape(ad)}',r['question'],re.I) or re.search(rf'{re.escape(ad)}[^$\n]*?\$([\d.]+)',r['question'],re.I)
     if mm:unit=float(mm.group(1))
   value=count*(unit-float(r.get('incentive_cost_usd') or 0))-spend if unit is not None else None
  else:value=count
  if value is None or value<0:excluded.append((ad,sid,'primary unavailable or negative'));continue
  caps=[]
  if scope['max_spend_usd'] is not None:caps.append(float(scope['max_spend_usd']))
  if lr and lr['max_spend_usd'] is not None:caps.append(float(lr['max_spend_usd']))
  if lr and lr['remaining_capacity'] is not None:
   if count<=0 or spend<=0: cap=0
   else:caps.append(float(lr['remaining_capacity'])/(count/spend));cap=min(caps)
  else:cap=min(caps) if caps else budget
  if cap<=0:excluded.append((ad,sid,'binding ad/scope cap is zero'));continue
  candidates.append({'ad':ad,'scope':sid,'spend':spend,'outcomes':count,'secondary_num':num,'secondary_den':den,'secondary_rate':sec,'value':value,'cap':cap,'limit_id':lr['limit_id'] if lr else None,'scope_cap':scope['max_spend_usd']})
 def rank(c):
  if r['objective']=='cost_per_outcome':return (c['value'],-c['outcomes'],c['ad'],c['scope'])
  if r['objective']=='net_value':return (-(c['value']/max(c['spend'],.01)),-c['outcomes'],c['ad'],c['scope'])
  return (-c['outcomes'],c['value'],c['ad'],c['scope'])
 candidates.sort(key=rank)
 scope_left={sid:(float(s['max_spend_usd']) if s['max_spend_usd'] is not None else budget) for sid,s in eligible.items()}
 pair_left={(x['ad'],x['scope']):x['cap'] for x in candidates};shared=[]
 for sm in re.finditer(r'shared cap covers (ad_\d+) and (ad_\d+) together',r['question'],re.I):
  versions=[(d,float(v)) for d,v in re.findall(r'shared cap (?:published and effective )?on (20\d{2}-\d{2}-\d{2}) (?:was|is) \$([\d.]+)',r['question'],re.I) if d<=cutoff]
  if versions:shared.append({'ads':set(sm.groups()),'remaining':max(versions)[1]})
 rem=budget; expected={}
 for c in candidates:
  amount=min(rem,c['cap'],scope_left[c['scope']],pair_left[(c['ad'],c['scope'])])
  for sh in shared:
   if c['ad'] in sh['ads']:amount=min(amount,sh['remaining'])
  amount=max(0,int(amount))
  if amount:
   expected[(c['ad'],c['scope'])]=amount;rem-=amount;scope_left[c['scope']]-=amount;pair_left[(c['ad'],c['scope'])]-=amount
   for sh in shared:
    if c['ad'] in sh['ads']:sh['remaining']-=amount
  if rem<1:break
 return candidates,excluded,expected,rem

def case_review_text(r,row,alloc,metrics,case_scopes,campaign_ads,ranked,excluded,rank_match,raw,src,trace):
 cutoff=r['as_of'];deadline=r['decision_deadline'];scope_ids={x['scope_id'] for x in case_scopes};ad_ids={x['ad_id'] for x in campaign_ads}
 deliveries=[x for x in raw['delivery_report'] if x['scope_id'] in scope_ids and x['ad_id'] in ad_ids]
 eligible_deliveries=[x for x in deliveries if x['delivery_date']<=cutoff];dmap={x['delivery_id']:x for x in eligible_deliveries};dids=set(dmap)
 outs=[x for x in raw['outcome_reports'] if x['delivery_id'] in dids and x['event']==r['success_event'] and x['stage']=='outcome']
 secs=[x for x in raw['secondary_reports'] if x['delivery_id'] in dids and x['metric']==r['secondary_metric']]
 visible_o=[x for x in outs if x['reported_on']<=cutoff];visible_s=[x for x in secs if x['reported_on']<=cutoff]
 latest_o={};latest_s={}
 for x in visible_o:
  if x['delivery_id'] not in latest_o or x['reported_on']>latest_o[x['delivery_id']]['reported_on']:latest_o[x['delivery_id']]=x
 for x in visible_s:
  if x['delivery_id'] not in latest_s or x['reported_on']>latest_s[x['delivery_id']]['reported_on']:latest_s[x['delivery_id']]=x
 brief_brand=next((a['brand'] for a in campaign_ads),None)
 brief_names=[p.stem for p in (DATA/'campaign_briefs').glob('*.md') if brief_brand and re.sub(r'[^a-z0-9]+','',p.stem.lower())==re.sub(r'[^a-z0-9]+','',brief_brand.lower())]
 trace_calls=trace.get('tool_calls',[]) if trace else [];trace_ids={sid for c in trace_calls for sid in c.get('returned_ids',[])}
 cite_ids=[x.get('source_id') for x in json.loads(row['evidence_refs_json'])] if row else []
 pending=[]
 for x in latest_s.values():
  if x.get('numerator') is None:
   d=dmap.get(x['delivery_id']);pending.append(f"{d['ad_id'] if d else '?'} settles {x.get('settles_on') or 'date not stated'}")
 after_o=sum(x['reported_on']>cutoff for x in outs);after_s=sum(x['reported_on']>cutoff for x in secs);after_d=sum(x['delivery_date']>cutoff for x in deliveries)
 evidence=(f"Brief {brief_names[0] if brief_names else (brief_brand or 'unmatched')}; {len(case_scopes)} case scopes ({sum(x['eligible']==1 for x in case_scopes)} eligible); "
  f"{len(eligible_deliveries)} campaign deliveries through {cutoff}; {len(latest_o)} latest qualifying-outcome snapshots (latest {max((x['reported_on'] for x in latest_o.values()),default='none')}); "
  f"{len(latest_s)} latest secondary snapshots (latest {max((x['reported_on'] for x in latest_s.values()),default='none')}); {after_d} future deliveries, {after_o} post-cutoff outcome reports, and {after_s} post-cutoff secondary reports excluded. "
  f"Pending by cutoff: {', '.join(pending) if pending else 'none'}. Decision deadline {deadline}. Citations {len(cite_ids)}; tool calls {len(trace_calls)}.")
 metric_by={(m.get('ad_variant_id'),m.get('scope',{}).get('scope_id')):m for m in metrics};rank_by={(x['ad'],x['scope']):x for x in ranked}
 reasoning=[]
 for a in alloc:
  key=(a.get('ad_variant_id'),a.get('scope',{}).get('scope_id'));m=metric_by.get(key);c=rank_by.get(key)
  if c:reasoning.append(f"{key[0]}/{key[1]}: observed spend ${c['spend']:.2f}, {c['outcomes']} outcomes, primary {c['value']:.2f}; secondary {c['secondary_num']}/{c['secondary_den']} = {c['secondary_rate']:.2f}% {r['secondary_operator']} {r['secondary_limit_pct']}%.")
  elif m:
   s=m.get('secondary',{});reasoning.append(f"{key[0]}/{key[1]}: reported primary {m.get('primary',{}).get('value')} ({m.get('primary',{}).get('status')}); secondary {s.get('numerator')}/{s.get('denominator')} = {s.get('value')}% {r['secondary_operator']} {r['secondary_limit_pct']}% ({s.get('status')}).")
 next_rejected=next((x for x in ranked if (x['ad'],x['scope']) not in {(a.get('ad_variant_id'),a.get('scope',{}).get('scope_id')) for a in alloc}),None)
 if next_rejected:reasoning.append(f"Top rejected passing option {next_rejected['ad']}/{next_rejected['scope']}: {next_rejected['outcomes']} outcomes, primary {next_rejected['value']:.2f}, secondary {next_rejected['secondary_num']}/{next_rejected['secondary_den']} = {next_rejected['secondary_rate']:.2f}%, available cap ${next_rejected['cap']:.2f}; objective order checked against funded placements.")
 elif excluded:reasoning.append(f"Highest evidence-blocked candidate {excluded[0][0]}/{excluded[0][1]} excluded: {excluded[0][2]}.")
 comps=json.loads(row['comparisons_json']) if row else [];creatives=json.loads(row['creative_recommendations_json']) if row else []
 analyzed=sum(x.get('status')=='analyzed' for x in comps);proposed=[x for x in comps if x.get('status')=='proposed']
 if analyzed or proposed:reasoning.append(f"Comparison review: {analyzed} completed comparisons analyzed, {len(proposed)} proposed designs; test arithmetic fields present: {sum('estimated_cost_usd' in x for x in proposed)}/{len(proposed)}, date checks: {sum('fits_deadline' in x for x in proposed)}/{len(proposed)}. Creative recommendations: {len(creatives)}; cited creative and comparison sources are checked against trace returns.")
 if not reasoning:reasoning.append('No placement has both supported primary evidence and a settled passing secondary result; question-specific creative/comparison evidence is listed in the cited sources.')
 decision=[]
 allocated_total=sum(float(x.get('allocation_usd',0)) for x in alloc)
 for a in alloc:
  sid=a.get('scope',{}).get('scope_id');ad=a.get('ad_variant_id');s=next((x for x in case_scopes if x['scope_id']==sid),{});lrrows=[x for x in raw['ad_limits'] if x['scope_id']==sid and x['ad_id']==ad and x['effective_on']<=cutoff and x['reported_on']<=cutoff];lr=max(lrrows,key=lambda x:(x['effective_on'],x['reported_on'])) if lrrows else None
  caps=[]
  if s.get('max_spend_usd') is not None:caps.append(f"scope {s['max_spend_usd']:.0f}")
  else:caps.append('scope cap NULL, no explicit cap')
  if lr and lr.get('max_spend_usd') is not None:caps.append(f"ad {float(lr['max_spend_usd']):.0f} ({lr['limit_id']})")
  c=rank_by.get((ad,sid));cap=c['cap'] if c else float(s.get('max_spend_usd') or float(r['budget_usd']))
  decision.append(f"{ad}/{sid} ${float(a['allocation_usd']):.0f} against {'; '.join(caps)}; independent usable ceiling ${cap:.2f}.")
 reconciles=abs(allocated_total+float(row['unallocated_budget_usd'])-float(r['budget_usd']))<.011 if row else False
 decision.append(f"Budget: ${allocated_total:.0f} allocated + ${float(row['unallocated_budget_usd']):.0f} unallocated = ${float(r['budget_usd']):.0f} ({'reconciles' if reconciles else 'does not reconcile'}). Objective simulation {'matches' if rank_match or not ranked else 'does not match'}; remaining amount is constrained by available cap/evidence or the request budget.")
 return evidence,' '.join(reasoning),' '.join(decision)

def evaluate(output_path=OUT,write_report=True,emit=True,case_ids=None):
 req=rows(DATA/'marketing_requests.csv'); sample=rows(DATA/'sample_marketing_requests.csv'); expected=rows(DATA/'sample_output.csv'); actual=rows(output_path)
 if case_ids is not None:req=[x for x in req if x['case_id'] in case_ids];sample=[];expected=[]
 byreq={x['case_id']:x for x in req}; actualmap={x['case_id']:x for x in actual}; src=source_maps(); scopes=src['scope']; ads=src['ad']; limits=src['ad-limit']
 raw={'delivery_report':read_table('delivery_report','delivery_report'),'outcome_reports':read_table('outcome_reports','outcome_reports'),'secondary_reports':read_table('secondary_reports','secondary_reports'),'ad_limits':read_table('ad_limits','ad_limits')}
 reports=[]; passn=failn=warnn=0; sample_lookup={x['case_id']:x for x in expected}; sample_ok=0; sample_metric_ok=0
 # Regression only: run the same deterministic API on the separate sample input pack.
 if case_ids is None:
  sys.path.insert(0,str(ROOT/'code'))
  from main import load as load_agent_data, Agent
  sample_agent=Agent(load_agent_data())
  sample_plans={x['case_id']:sample_agent.plan(x) for x in sample}
 else:sample_plans={}
 for se in expected:
  p=sample_plans[se['case_id']]
  aa=sorted((x['ad_variant_id'],x['scope']['scope_id'],float(x['allocation_usd'])) for x in p['allocations'])
  ea=sorted((x['ad_variant_id'],x['scope']['scope_id'],float(x['allocation_usd'])) for x in json.loads(se['allocations_json']))
  if aa==ea and abs(float(p['unallocated'])-float(se['unallocated_budget_usd']))<.01: sample_ok+=1
  sm={(x['ad_variant_id'],x['scope']['scope_id']):x for x in json.loads(se['decision_metrics_json'])};am={(x['ad_variant_id'],x['scope']['scope_id']):x for x in p['metrics']}
  if all(k in am and sm[k]['primary'].get('value')==am[k]['primary'].get('value') and sm[k]['secondary'].get('value')==am[k]['secondary'].get('value') and sm[k]['secondary'].get('meets_limit')==am[k]['secondary'].get('meets_limit') for k in sm): sample_metric_ok+=1
 for r in req:
  cid=r['case_id']; reasons=[]; row=actualmap.get(cid)
  if row is None: reasons.append('missing scored case')
  else:
   try:
    alloc=json.loads(row['allocations_json']); metrics=json.loads(row['decision_metrics_json']); refs=json.loads(row['evidence_refs_json']); json.loads(row['creative_recommendations_json']);json.loads(row['comparisons_json'])
    if not all(isinstance(json.loads(row[k]),list) for k in ('allocations_json','decision_metrics_json','creative_recommendations_json','comparisons_json','evidence_refs_json')): reasons.append('JSON cell is not an array')
   except Exception as e: alloc=[];metrics=[];refs=[];reasons.append(f'JSON parse error: {e}')
   total=sum(float(a['allocation_usd']) for a in alloc)
   if abs(total+float(row['unallocated_budget_usd'])-float(r['budget_usd']))>.011: reasons.append('budget does not reconcile')
   sc_rows={s['scope_id']:s for s in scopes.values() if s['case_id']==cid}
   campaign_ads={a['ad_id'] for a in ads.values() if a['campaign_id']==r['campaign_id'] and a['ad_source']=='campaign'}
   sums={}
   for a in alloc:
    ad=a.get('ad_variant_id'); sid=a.get('scope',{}).get('scope_id'); amount=float(a.get('allocation_usd',0)); sums[sid]=sums.get(sid,0)+amount
    if sid not in sc_rows or sc_rows[sid]['eligible']!=1: reasons.append(f'ineligible/unknown scope {sid}')
    if ad not in campaign_ads: reasons.append(f'wrong-campaign ad {ad}')
    if amount<0 or amount!=int(amount): reasons.append(f'invalid allocation amount {amount}')
    applicable=[l for l in limits.values() if l['scope_id']==sid and l['ad_id']==ad and l['effective_on']<=r['as_of'] and l['reported_on']<=r['as_of']]
    if applicable:
     latest=max(applicable,key=lambda x:(x['effective_on'],x['reported_on']))
     if latest['max_spend_usd'] is not None and amount>float(latest['max_spend_usd'])+.001: reasons.append(f'ad cap exceeded {ad}/{sid}')
     if latest['remaining_capacity'] is not None:
      dc=conn('delivery_report');oc=conn('outcome_reports');hist=[dict(z) for z in dc.execute('select * from delivery_report where scope_id=? and ad_id=? and delivery_date<=?',(sid,ad,r['as_of']))];hs=sum(float(z['spend_usd']) for z in hist);ho=0
      for hd in hist:
       hr=oc.execute('select count from outcome_reports where delivery_id=? and event=? and stage=? and reported_on<=? order by reported_on desc limit 1',(hd['delivery_id'],r['success_event'],'outcome',r['as_of'])).fetchone()
       if hr and hr['count'] is not None:ho+=int(hr['count'])
      dc.close();oc.close()
      if hs>0 and ho>0 and amount>float(latest['remaining_capacity'])/(ho/hs)+.001: reasons.append(f'remaining unit capacity exceeded {ad}/{sid}')
   for sid,amount in sums.items():
    cap=sc_rows[sid]['max_spend_usd']
    if cap is not None and amount>float(cap)+.001: reasons.append(f'scope cap exceeded {sid}')
   for sm in re.finditer(r'shared cap covers (ad_\d+) and (ad_\d+) together',r['question'],re.I):
    versions=[]
    for cm in re.finditer(r'shared cap (?:published and effective )?on (20\d{2}-\d{2}-\d{2}) (?:was|is) \$([\d.]+)',r['question'],re.I):
     if cm.group(1)<=r['as_of']:versions.append((cm.group(1),float(cm.group(2))))
    if versions:
     _,cap=max(versions,key=lambda x:x[0]);group={sm.group(1),sm.group(2)};used=sum(float(a['allocation_usd']) for a in alloc if a.get('ad_variant_id') in group)
     if used>cap+.001:reasons.append(f'shared ad cap exceeded for {sorted(group)}')
   # Every citation must resolve, and time-bounded evidence must be visible at cutoff.
   for x in refs:
    sid=x.get('source_id',''); found=False
    for prefix,mp in src.items():
     if sid in mp: found=True; ob=mp[sid]
      # source-map key checks occur below
    if not found: reasons.append(f'unresolved citation {sid}')
    else:
     ob=next(mp[sid] for mp in src.values() if sid in mp)
     if 'reported_on' in ob and ob['reported_on']>r['as_of']: reasons.append(f'future citation {sid}')
     if 'effective_on' in ob and ob['effective_on']>r['as_of']: reasons.append(f'future-effective citation {sid}')
   # Metrics are checked against raw evidence by delivery and latest snapshot.
   delivery=conn('delivery_report'); outcome=conn('outcome_reports'); secondary=conn('secondary_reports')
   for m in metrics:
    ad=m.get('ad_variant_id');sid=m.get('scope',{}).get('scope_id')
    if sid not in sc_rows or ad not in campaign_ads: reasons.append(f'metric has invalid placement {ad}/{sid}');continue
    ds=[dict(x) for x in delivery.execute('select * from delivery_report where scope_id=? and ad_id=? and delivery_date<=?',(sid,ad,r['as_of']))]
    spend=sum(float(d['spend_usd']) for d in ds); counts=[]; nums=[]; dens=[];pending=False
    for d in ds:
     oo=outcome.execute('select * from outcome_reports where delivery_id=? and event=? and stage=? and reported_on<=? order by reported_on desc limit 1',(d['delivery_id'],r['success_event'],'outcome',r['as_of'])).fetchone()
     if oo is None or oo['count'] is None: pending=True
     else: counts.append(int(oo['count']))
     ss=secondary.execute('select * from secondary_reports where delivery_id=? and metric=? and reported_on<=? order by reported_on desc limit 1',(d['delivery_id'],r['secondary_metric'],r['as_of'])).fetchone()
     if ss is None or ss['numerator'] is None: pending=True
     else: nums.append(int(ss['numerator']));dens.append(int(ss['denominator'] or 0))
    if not ds: reasons.append(f'metric placement has no raw deliveries {ad}/{sid}')
    else:
     pc=sum(counts); pobj=m.get('primary',{}); sval=m.get('secondary',{}); den=sum(dens);num=sum(nums)
     if pobj.get('status')=='confirmed' and not pending and pc:
      value=float(r['outcome_value_usd']) if r['outcome_value_usd'] else None
      if r['objective']=='net_value' and value is None:
       q=r['question'];match=re.search(rf'\$([0-9]+(?:\.[0-9]+)?)\s+per[^.\n]*?{re.escape(ad)}',q,re.I)
       if not match:match=re.search(rf'{re.escape(ad)}[^$\n]*?\$([0-9]+(?:\.[0-9]+)?)',q,re.I)
       if r['objective']=='net_value' and value is None and not match:
        match=re.search(r'contribution is \$([0-9]+(?:\.[0-9]+)?)\s+per qualifying order',next((l['reason'] for l in limits.values() if l['ad_id']==ad and l['scope_id']==sid and l['effective_on']<=r['as_of'] and l['reported_on']<=r['as_of']),''),re.I)
       if match:value=float(match.group(1))
      if r['objective']=='cost_per_outcome':expectedval=spend/pc
      elif r['objective']=='net_value' and value is not None:expectedval=pc*(value-float(r.get('incentive_cost_usd') or 0))-spend
      else:expectedval=pc
      if pobj.get('value') is not None and abs(float(pobj['value'])-expectedval)>.011: reasons.append(f'primary metric mismatch {ad}/{sid}')
     if pobj.get('status')=='projected':
      al=next((float(a['allocation_usd']) for a in alloc if a.get('ad_variant_id')==ad and a.get('scope',{}).get('scope_id')==sid),None)
      expected_projection=None
      if 'cannot be prorated' in r['question'].lower() and 'two-market bundle:' in r['question'].lower():
       segment=re.split(r'buy each option at most once',r['question'],flags=re.I)[0].split('Two-market bundle:',1)[-1]
       menu=re.findall(r'\$([\d.]+) on (\w+(?:\s+\w+)?) (ad_\d+) for (\d+) qualifying orders',segment,re.I)
       match=next((x for x in menu if x[2]==ad),None)
       if match:expected_projection=float(match[3])
      elif al is not None and spend>0:
       projection=int(al*pc/spend)
       if pobj.get('name')=='projected_outcomes': expected_projection=float(projection)
       else:
        value=float(r['outcome_value_usd']) if r['outcome_value_usd'] else None
        if value is None:
         mm=re.search(rf'\$([0-9]+(?:\.[0-9]+)?)\s+per[^.\n]*?{re.escape(ad)}',r['question'],re.I)
         if mm:value=float(mm.group(1))
        if value is None:
         l=next((l for l in limits.values() if l['ad_id']==ad and l['scope_id']==sid and l['effective_on']<=r['as_of'] and l['reported_on']<=r['as_of']),None)
         mm=re.search(r'contribution is \$([0-9]+(?:\.[0-9]+)?)\s+per qualifying order',l['reason'],re.I) if l else None
         if mm:value=float(mm.group(1))
        expected_projection=projection*(value-float(r.get('incentive_cost_usd') or 0))-al if value is not None else None
      if expected_projection is not None and pobj.get('value') is not None and abs(float(pobj['value'])-expected_projection)>.011:reasons.append(f'projected metric mismatch {ad}/{sid}')
     if sval.get('status')=='bounded':
      cohort=re.search(r'fixed\s+(\d+)-checkout cohort:\s*(\d+|one|two|three|four|five|six) have been adjudicated and (\d+|one|two|three|four|five|six) are unresolved',r['question'],re.I);known=re.search(r'(\d+) misroutes among the (\d+) adjudicated checkouts',r['question'],re.I)
      if not cohort or not known: reasons.append(f'unrequested bounded secondary result {ad}/{sid}')
      elif re.search(r'\b(prueba|comparte|enlace)\b',next((x['ad_copy'] or '' for x in ads.values() if x['ad_id']==ad),''),re.I) is None:reasons.append(f'bounded secondary attached to non-Spanish arm {ad}/{sid}')
      else:
       words={'one':1,'two':2,'three':3,'four':4,'five':5,'six':6};n=int(cohort.group(1));done=words.get(cohort.group(2).lower(),int(cohort.group(2)) if cohort.group(2).isdigit() else 0);unknown=words.get(cohort.group(3).lower(),int(cohort.group(3)) if cohort.group(3).isdigit() else 0);observed=int(known.group(1));best=100*observed/n;worst=100*(observed+unknown)/n;max_allowed=math.floor(float(r['secondary_limit_pct'])*n/100+1e-9);passes=(worst<=float(r['secondary_limit_pct']) if r['secondary_operator']=='<=' else worst>=float(r['secondary_limit_pct']))
       if sval.get('best_case_rate_pct')!=round(best,2) or sval.get('worst_case_rate_pct')!=round(worst,2) or sval.get('tolerable_additional_misroutes')!=max(0,max_allowed-observed):reasons.append(f'bounded secondary calculation mismatch {ad}/{sid}')
       if sval.get('value') is None or abs(float(sval['value'])-worst)>.011 or sval.get('meets_limit') is not passes:reasons.append(f'bounded secondary limit check mismatch {ad}/{sid}')
     if sval.get('status')=='confirmed' and den:
      expectedrate=100*num/den; op=r['secondary_operator']; bound=float(r['secondary_limit_pct']); meets=expectedrate<=bound if op=='<=' else expectedrate>=bound
      if sval.get('value') is not None and abs(float(sval['value'])-expectedrate)>.011: reasons.append(f'secondary metric mismatch {ad}/{sid}')
      if sval.get('meets_limit') is not meets: reasons.append(f'secondary limit check mismatch {ad}/{sid}')
   delivery.close();outcome.close();secondary.close()
   metricmap={(m.get('ad_variant_id'),m.get('scope',{}).get('scope_id')):m for m in metrics}
   for a in alloc:
    m=metricmap.get((a.get('ad_variant_id'),a.get('scope',{}).get('scope_id')))
    if not m:reasons.append(f"allocation lacks supporting metrics {a.get('ad_variant_id')}/{a.get('scope',{}).get('scope_id')}")
    elif (m.get('secondary',{}).get('status')!='confirmed' and not ('cannot be prorated' in r['question'].lower() and m.get('secondary',{}).get('status')=='projected') and not (m.get('secondary',{}).get('status')=='bounded' and m.get('secondary',{}).get('meets_limit') is True)) or m.get('secondary',{}).get('meets_limit') is not True:reasons.append(f"allocation lacks passing secondary evidence {a.get('ad_variant_id')}/{a.get('scope',{}).get('scope_id')}")
   # Fixed reservation menus have their own indivisibility/objective rule; all
   # ordinary rollout plans are independently simulated from raw records.
   special=('cannot be prorated' in r['question'].lower() or 'book at most one complete block' in r['question'].lower() or 'reservations are full-budget alternatives' in r['question'].lower() or 'reservations are full budget alternatives' in r['question'].lower())
   if not special:
    pool=[a for a in ads.values() if a['campaign_id']==r['campaign_id'] and a['ad_source']=='campaign']
    ranked,excluded,expected_alloc,expected_rem=rank_candidates(r,list(sc_rows.values()),pool,raw)
    actual_alloc={(a.get('ad_variant_id'),a.get('scope',{}).get('scope_id')):int(float(a.get('allocation_usd',0))) for a in alloc if float(a.get('allocation_usd',0))>0}
    if actual_alloc!=expected_alloc:
     better=[x for x in ranked if (x['ad'],x['scope']) in expected_alloc and actual_alloc.get((x['ad'],x['scope']),0)<expected_alloc[(x['ad'],x['scope'])]]
     detail=', '.join(f"{x['ad']}/{x['scope']} {r['objective']}={x['value']:.2f} cap=${x['cap']:.2f}" for x in better[:3]) or 'simulated cap-aware allocation differs'
     reasons.append('objective ranking/allocation mismatch: '+detail)
  trace_path=ROOT/'code'/'traces'/f'{cid}.json'
  trace={}
  if row and trace_path.exists():
   try:
    trace=json.loads(trace_path.read_text(encoding='utf-8'))
    retrieved=set(trace.get('retrieved_record_ids',[]))
    for citation in refs:
     if citation.get('source_id') not in retrieved: reasons.append(f"citation absent from scored trace {citation.get('source_id')}")
    if trace.get('as_of')!=r['as_of']: reasons.append('trace cutoff does not match request')
    for call in trace.get('tool_calls',[]):
     call_cutoff=call.get('arguments',{}).get('as_of')
     if call_cutoff and call_cutoff!=r['as_of']: reasons.append(f"trace cutoff mismatch in {call.get('tool')}")
   except Exception as e: reasons.append(f'trace parse error: {e}')
  elif row: reasons.append('missing scored agent trace')
  if reasons: verdict='FAIL'; failn+=1
  else:
   gaps=question_gaps(r,row,limits,scopes) if row else ['missing output row']
   thin=bool(gaps)
   verdict='PASS WITH WARNINGS' if thin else 'PASS'
   if thin: warnn+=1
   else: passn+=1
  if reasons: detail='Audit findings: '+'; '.join(reasons)
  elif thin: detail='Missing requested outputs: '+'; '.join(gaps)
  else:
   try:
    review_scopes=[s for s in scopes.values() if s['case_id']==cid]
    campaign_ads_rows=[a for a in ads.values() if a['campaign_id']==r['campaign_id'] and a['ad_source']=='campaign']
    if not ('cannot be prorated' in r['question'].lower() or 'book at most one complete block' in r['question'].lower() or 'reservations are full-budget alternatives' in r['question'].lower() or 'reservations are full budget alternatives' in r['question'].lower()):
     ranked,excluded,expected_alloc,expected_rem=rank_candidates(r,review_scopes,campaign_ads_rows,raw)
    else: ranked,excluded,expected_alloc,expected_rem=[],[],{},float(r['budget_usd'])
    rank_match=not expected_alloc or {(a.get('ad_variant_id'),a.get('scope',{}).get('scope_id')):int(float(a.get('allocation_usd',0))) for a in alloc if float(a.get('allocation_usd',0))>0}==expected_alloc
    evidence_text,reasoning_text,decision_text=case_review_text(r,row,alloc,metrics,review_scopes,campaign_ads_rows,ranked,excluded,rank_match,raw,src,trace)
    detail='**Evidence reviewed:** '+evidence_text+'\n\n**Reasoning and ranking:** '+reasoning_text+'\n\n**Decision and budget:** '+decision_text
   except Exception as e: detail=f'Raw input audit passed; case report detail formatting failed: {e}'
  reports.append(f"### {cid}: {verdict}\n\n"+detail)
 summary=f"# Evaluation results\n\nAudited {len(req)} scored requests from raw SQLite evidence. Verdicts: PASS {passn}, PASS WITH WARNINGS {warnn}, FAIL {failn}.\n\nSample agreement: allocations and unallocated budget {sample_ok}/37; key metrics and limit checks {sample_metric_ok}/37. Scored checks include request-specific creative, test, benchmark, projection, funnel, and stress outputs; any remaining thin area is named under that case's warning.\n\n"
 summary+='## Summary\n\n| Verdict | Cases |\n|---|---:|\n| PASS | '+str(passn)+' |\n| PASS WITH WARNINGS | '+str(warnn)+' |\n| FAIL | '+str(failn)+' |\n\n## Case verdicts\n\n'+'\n\n'.join(reports)+'\n'
 if write_report:(EVAL/'evaluation.md').write_text(summary,encoding='utf-8')
 if emit:print(f'PASS={passn} WARN={warnn} FAIL={failn}; sample allocation={sample_ok}/37 metrics={sample_metric_ok}/37')
 return {'pass':passn,'warn':warnn,'fail':failn,'sample_allocations':sample_ok,'sample_metrics':sample_metric_ok,'reports':reports}
def selftest():
 """Inject controlled faults into temporary CSV copies and require the audit to catch each."""
 baseline=rows(OUT); reqs={x['case_id']:x for x in rows(DATA/'marketing_requests.csv')}; scopes=source_maps()['scope']; limits=source_maps()['ad-limit']
 def mutate_first(predicate,mutator):
  for row in baseline:
   if predicate(row,reqs[row['case_id']]):
    copy=copy_module_row(row);mutator(copy,reqs[row['case_id']]);return copy
  raise RuntimeError('no suitable case found for an evaluator fault injection')
 def run(label,badrow,expected):
  changed=[dict(x) for x in baseline];idx=next(i for i,x in enumerate(changed) if x['case_id']==badrow['case_id']);changed[idx]=badrow
  with tempfile.TemporaryDirectory(prefix='orchestrate-eval-selftest-') as td:
   path=Path(td)/'output.csv'
   with path.open('w',encoding='utf-8',newline='') as f:
    w=csv.DictWriter(f,fieldnames=OUTFIELDS);w.writeheader();w.writerows(changed)
   result=evaluate(path,write_report=False,emit=False,case_ids={badrow['case_id']})
  text=' '.join(result['reports'])
  if expected not in text: raise AssertionError(f'{label}: audit did not detect expected fault ({expected})')
  print(f'PASS selftest: {label}')
 def allocation_data(row):return json.loads(row['allocations_json']),json.loads(row['decision_metrics_json'])
 # Scope ceiling.
 bad=mutate_first(lambda x,r:any(scopes.get(a.get('scope',{}).get('scope_id'),{}).get('max_spend_usd') is not None for a in json.loads(x['allocations_json'])),lambda x,r:None)
 aa,_=allocation_data(bad);a=next(a for a in aa if scopes[a['scope']['scope_id']]['max_spend_usd'] is not None);a['allocation_usd']=float(scopes[a['scope']['scope_id']]['max_spend_usd'])+1;bad['allocations_json']=json.dumps(aa,separators=(',',':'));run('scope cap',bad,'scope cap exceeded')
 # Secondary calculation.
 bad=mutate_first(lambda x,r:bool(json.loads(x['decision_metrics_json'])),lambda x,r:None);_,mm=allocation_data(bad);mm[0]['secondary']['value']=float(mm[0]['secondary'].get('value') or 0)+17;bad['decision_metrics_json']=json.dumps(mm,separators=(',',':'));run('secondary metric',bad,'secondary metric mismatch')
 # Ineligible placement.
 def pick_ineligible(x,r):
  sr=[s for s in scopes.values() if s['case_id']==r['case_id'] and s['eligible']==0]
  return bool(sr and json.loads(x['allocations_json']))
 def do_ineligible(x,r):
  aa,_=allocation_data(x);aa[0]['scope']={'scope_id':next(s['scope_id'] for s in scopes.values() if s['case_id']==r['case_id'] and s['eligible']==0)};x['allocations_json']=json.dumps(aa,separators=(',',':'))
 run('ineligible scope',mutate_first(pick_ineligible,do_ineligible),'ineligible/unknown scope')
 # Future-dated citation.
 allsrc=source_maps();
 def pick_future(x,r):return any(v.get('reported_on','')>r['as_of'] for mp in allsrc.values() for v in mp.values())
 def do_future(x,r):
  future=next((('outcome-report',v['report_id']) for v in allsrc['outcome-report'].values() if v.get('reported_on','')>r['as_of']),None)
  if future is None:future=next((('secondary-report',v['report_id']) for v in allsrc['secondary-report'].values() if v.get('reported_on','')>r['as_of']))
  refs=json.loads(x['evidence_refs_json']);refs.append({'source_id':future[1],'detail':'selftest future record'});x['evidence_refs_json']=json.dumps(refs,separators=(',',':'))
 run('future citation',mutate_first(pick_future,do_future),'future citation')
 # Primary arithmetic.
 def primok(x,r):return any(m.get('primary',{}).get('status')=='confirmed' and m.get('primary',{}).get('value') is not None for m in json.loads(x['decision_metrics_json']))
 def do_prim(x,r):
  _,mm=allocation_data(x);m=next(m for m in mm if m.get('primary',{}).get('status')=='confirmed' and m.get('primary',{}).get('value') is not None);m['primary']['value']=float(m['primary']['value'])+1;x['decision_metrics_json']=json.dumps(mm,separators=(',',':'))
 run('primary arithmetic',mutate_first(primok,do_prim),'primary metric mismatch')
 # Funding with failed guardrail.
 def fundok(x,r):
  aa,mm=allocation_data(x);return bool(aa and any(m.get('ad_variant_id')==aa[0]['ad_variant_id'] and m.get('scope',{}).get('scope_id')==aa[0]['scope']['scope_id'] and m.get('secondary',{}).get('meets_limit') is True for m in mm))
 def do_fund(x,r):
  aa,mm=allocation_data(x);a=aa[0];m=next(m for m in mm if m.get('ad_variant_id')==a['ad_variant_id'] and m.get('scope',{}).get('scope_id')==a['scope']['scope_id']);m['secondary']['meets_limit']=False;x['decision_metrics_json']=json.dumps(mm,separators=(',',':'))
 run('failed secondary funding',mutate_first(fundok,do_fund),'allocation lacks passing secondary evidence')
 # Budget arithmetic.
 def budgetok(x,r):return bool(json.loads(x['allocations_json']))
 def do_budget(x,r):
  aa,_=allocation_data(x);aa[0]['allocation_usd']=float(aa[0]['allocation_usd'])-1;x['allocations_json']=json.dumps(aa,separators=(',',':'))
 run('budget reconciliation',mutate_first(budgetok,do_budget),'budget does not reconcile')
 # Replace a funded placement with a higher historical-cost eligible alternative
 # in the same scope, retaining its independently supported metrics and amount.
 raw={'delivery_report':read_table('delivery_report','delivery_report'),'outcome_reports':read_table('outcome_reports','outcome_reports'),'secondary_reports':read_table('secondary_reports','secondary_reports'),'ad_limits':read_table('ad_limits','ad_limits')}
 ranked_swap=None
 for original in baseline:
  rr=reqs[original['case_id']];aa,mm=allocation_data(original);sc=[s for s in scopes.values() if s['case_id']==rr['case_id']];pool=[a for a in allsrc['ad'].values() if a['campaign_id']==rr['campaign_id'] and a['ad_source']=='campaign']
  if not aa:continue
  ranked,_,expected,_=rank_candidates(rr,sc,pool,raw);byrank={(c['ad'],c['scope']):c for c in ranked};mmkeys={(m.get('ad_variant_id'),m.get('scope',{}).get('scope_id')) for m in mm};funded={(a['ad_variant_id'],a['scope']['scope_id']) for a in aa}
  for a in aa:
   key=(a['ad_variant_id'],a['scope']['scope_id']);inc=byrank.get(key)
   if not inc:continue
   alt=next((c for c in ranked if c['scope']==key[1] and (c['ad'],c['scope']) not in funded and ranked.index(c)>ranked.index(inc) and c['cap']>=float(a['allocation_usd']) and (c['ad'],c['scope']) in mmkeys),None)
   if alt:
    changed=dict(original);changed['allocations_json']=str(original['allocations_json']);newalloc=[dict(z) for z in aa];target=next(z for z in newalloc if z['ad_variant_id']==key[0] and z['scope']['scope_id']==key[1]);target['ad_variant_id']=alt['ad'];changed['allocations_json']=json.dumps(newalloc,separators=(',',':'));ranked_swap=changed;break
  if ranked_swap:break
 if not ranked_swap:
  for original in baseline:
   rr=reqs[original['case_id']];aa,mm=allocation_data(original);sc=[s for s in scopes.values() if s['case_id']==rr['case_id']];pool=[a for a in allsrc['ad'].values() if a['campaign_id']==rr['campaign_id'] and a['ad_source']=='campaign']
   if not aa:continue
   ranked,_,_,_=rank_candidates(rr,sc,pool,raw);mmkeys={(m.get('ad_variant_id'),m.get('scope',{}).get('scope_id')) for m in mm};alt=next((c for c in ranked[1:] if c['cap']>=1 and (c['ad'],c['scope']) in mmkeys),None)
   if alt:
    changed=dict(original);changed['allocations_json']=json.dumps([{'ad_variant_id':alt['ad'],'scope':{'scope_id':alt['scope']},'allocation_usd':1}],separators=(',',':'));changed['unallocated_budget_usd']=str(float(rr['budget_usd'])-1);ranked_swap=changed;break
 if ranked_swap:run('costlier-option ranking',ranked_swap,'objective ranking/allocation mismatch')
 else:raise RuntimeError('no cap-respecting, supported lower-ranked alternative found for ranking fault injection')
 # Test design completeness.
 def testok(x,r):return any(c.get('status')=='proposed' for c in json.loads(x['comparisons_json']))
 def do_test(x,r):
  cc=json.loads(x['comparisons_json']);next(c for c in cc if c.get('status')=='proposed')['decision_rule']='';x['comparisons_json']=json.dumps(cc,separators=(',',':'))
 run('test decision rule',mutate_first(testok,do_test),'proposed test omits design or decision-rule fields')
 print('Evaluator selftest passed: 9 injected faults detected; source output untouched.')

def copy_module_row(row):return dict(row)
OUTFIELDS=['case_id','allocations_json','unallocated_budget_usd','decision_metrics_json','creative_recommendations_json','comparisons_json','evidence_refs_json','rationale']
if __name__=='__main__':
 parser=argparse.ArgumentParser();parser.add_argument('--selftest',action='store_true');args=parser.parse_args()
 selftest() if args.selftest else evaluate()
