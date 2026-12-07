"""The 'Re-run analysis' control shared by the report, summary and patterns pages.

The pages are static, so they cannot start a run themselves without a GitHub
token, and a token kept in a github.io page's storage would be readable by
every page on that domain.  The control therefore opens the workflow's "Run
workflow" form on GitHub (one click for anyone with write access), and reads
the workflow's latest run from GitHub's public API to say whether a run is
queued or in progress and, once a newer analysis has been published, offers a
reload.  Polling happens only while a run is active (60 unauthenticated calls
per hour per address is GitHub's limit).
"""

CSS = (".rerun{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0 2px;font-size:12.5px}"
       ".rerun a.btn,.rerun button{font:inherit;font-size:12.5px;border:1px solid var(--acc);color:var(--acc);"
       "background:var(--accbg);border-radius:8px;padding:4px 10px;cursor:pointer;text-decoration:none;white-space:nowrap}"
       ".rerun .st{color:var(--mut)}")

# rerunWidget(element, workflow page URL, ISO time the page's data was generated)
JS = r"""
function rerunWidget(el,u,generated){if(!el||!u||!/^https:\/\//.test(u))return;
 const e=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
 const ago=t=>{const m=Math.round((Date.now()-Date.parse(t))/60000);return m<1?'just now':m<60?m+' min ago':m<1440?Math.round(m/60)+' h ago':Math.round(m/1440)+' d ago'};
 el.className='rerun';
 el.innerHTML=`<a class="btn" href="${e(u)}" target="_blank" rel="noopener" title="Opens the workflow on GitHub. Press &quot;Run workflow&quot; there (needs write access to the repository); tick &quot;Recompute from scratch&quot; to ignore all caches. The pages update when the run finishes, usually within 10 minutes.">&#8635; Re-run analysis</a><span class="st">data from ${e(generated?ago(generated):'?')}</span>`;
 const m=u.match(/^https:\/\/github\.com\/([^/]+\/[^/]+)\/actions\/workflows\/([^/?#]+)/);if(!m)return;
 const st=el.querySelector('.st'),api=`https://api.github.com/repos/${m[1]}/actions/workflows/${m[2]}/runs?per_page=1`,gen=Date.parse(generated||0);
 async function poll(){let run;try{const r=await fetch(api,{headers:{Accept:'application/vnd.github+json'}});if(!r.ok)return;run=((await r.json()).workflow_runs||[])[0]}catch(_){return}
  if(!run)return;
  if(run.status!=='completed'){st.innerHTML=`data from ${e(ago(generated))} &middot; a new analysis is ${run.status==='in_progress'?'running':'queued'} (started ${e(ago(run.run_started_at||run.created_at))}) &middot; <a href="${e(run.html_url)}" target="_blank" rel="noopener">watch</a>`;setTimeout(poll,60000);return}
  if(run.conclusion==='success'&&Date.parse(run.updated_at)>gen+120000)st.innerHTML=`data from ${e(ago(generated))} &middot; a newer analysis finished ${e(ago(run.updated_at))} <button type="button">Reload</button>`,st.querySelector('button').onclick=()=>location.reload();
  else if(run.conclusion&&run.conclusion!=='success')st.innerHTML=`data from ${e(ago(generated))} &middot; the last run ${e({failure:'failed',cancelled:'was cancelled',timed_out:'timed out',action_required:'is waiting for approval'}[run.conclusion]||'ended: '+run.conclusion)} <a href="${e(run.html_url)}" target="_blank" rel="noopener">(details)</a>`}
 poll()}
"""


def inject(page: str) -> str:
    """Put the control's style and script into a page that has the two placeholders."""
    return page.replace("/*__RERUN_CSS__*/", CSS).replace("/*__RERUN_JS__*/", JS)
