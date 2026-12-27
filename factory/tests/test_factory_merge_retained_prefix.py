"""Disconnected planner regression for #978's retained preview refs."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import factory_merge_batch as b

BASE="d"*40
SHA="e"*40
PR1=b.Candidate(8147,"a"*40)
PR2=b.Candidate(8159,"b"*40)
PR3=b.Candidate(8160,"c"*40)


def ref(batch, base=BASE):
    return "refs/heads/"+b._preview_ref(base,batch)


def git_inventory(rows):
    def git(work,*args):
        assert args[:3] == ("ls-remote","--heads","origin")
        matched="\n".join(f"{SHA}\t{r}" for r in rows if r in args[3:])
        return subprocess.CompletedProcess(args,0,matched,"")
    return Mock(side_effect=git)


class RetainedPrefix(unittest.TestCase):
    def test_prior_single_preview_is_preferred_over_new_wider_batch(self):
        git=git_inventory([ref([PR1])])
        with patch.object(b.mh,"evaluate",side_effect=AssertionError("no Actions lookup")), \
             patch.object(b.mh,"_gh",side_effect=AssertionError("no CI trigger")):
            resume=b.retained_prefix(Path("."),BASE,[PR1,PR2],git_fn=git)
            self.assertEqual(resume,1)
            self.assertEqual(b.next_action([PR1,PR2],{},resume_prefix=resume).prefix_len,1)
            self.assertEqual(
                b.next_action([PR1,PR2],{1:"green"},resume_prefix=resume).landed_len,1)
        git.assert_called_once_with(Path("."),"ls-remote","--heads","origin",ref([PR1]))

    def test_retained_pending_never_widens_or_lands_unproven_prefix(self):
        for verdict in ("pending","unverified","timeout","error","red","conflict"):
            with self.subTest(verdict=verdict):
                a=b.next_action([PR1,PR2],{1:verdict},resume_prefix=1)
                self.assertEqual((a.kind,a.landed_len),("land",0))

    def test_changed_base_head_order_or_ref_absent_use_existing_full_probe(self):
        git=git_inventory([ref([PR1])])
        for base,batch in (("f"*40,[PR1,PR2]),(BASE,[b.Candidate(8147,"f"*40),PR2]),
                            (BASE,[PR2,PR1])):
            with self.subTest(base=base,batch=batch):
                resume=b.retained_prefix(Path("."),base,batch,git_fn=git)
                self.assertIsNone(resume)
                self.assertEqual(b.next_action(batch,{},resume_prefix=resume).prefix_len,2)

    def test_one_bounded_query_prefers_shortest_retained_prefix(self):
        batch=[PR1,PR2,PR3]
        git=git_inventory([ref(batch[:2]),ref(batch[:1])])
        self.assertEqual(b.retained_prefix(Path("."),BASE,batch,git_fn=git),1)
        git.assert_called_once_with(Path("."),"ls-remote","--heads","origin",
                                    ref(batch[:1]),ref(batch[:2]))

    def test_resume_two_prs_bounds_red_fallback_to_prior_prefix(self):
        batch=[PR1,PR2,PR3]
        resume=b.retained_prefix(Path("."),BASE,batch,git_fn=git_inventory([ref(batch[:2])]))
        self.assertEqual(resume,2)
        self.assertEqual(b.next_action(batch,{},resume_prefix=resume).prefix_len,2)
        self.assertEqual(b.next_action(batch,{2:"red"},resume_prefix=resume).prefix_len,1)
        self.assertEqual(b.next_action(batch,{2:"red",1:"green"},resume_prefix=resume).landed_len,1)

    def test_malformed_inventory_never_selects_or_lands(self):
        for output in ("junk",f"{SHA}\t{ref([PR2])}",f"x\t{ref([PR1])}",
                       f"{SHA}\t{ref([PR1])}\n{SHA}\t{ref([PR1])}"):
            with self.subTest(output=output),self.assertRaises(b.mh.GitHubError):
                b.retained_prefix(Path("."),BASE,[PR1,PR2],git_fn=Mock(
                    return_value=subprocess.CompletedProcess([],0,output,"")))

    def test_inventory_size_bound_and_existing_workflow_wiring(self):
        batch=[b.Candidate(n, f"{n:040d}") for n in range(1,b.MAX_BATCH_SIZE+2)]
        git=Mock(side_effect=AssertionError("oversized inventory must never be read"))
        with self.assertRaises(ValueError):
            b.retained_prefix(Path("."),BASE,batch,git_fn=git)
        git.assert_not_called()
        workflow=(Path(__file__).resolve().parents[2]/".github/workflows/factory-ready-merge-drain.yml").read_text()
        claim=workflow.index('first_pr="$pr"')
        discovery=workflow.index('"$batch_script" retained-prefix')
        plan=workflow.index('"$batch_script" next',discovery)
        probe=workflow.index('"$batch_script" probe',plan)
        self.assertLess(claim,discovery)
        self.assertLess(discovery,plan)
        self.assertLess(plan,probe)
        self.assertIn('"${resume_args[@]}"',workflow[plan:probe])
        self.assertIn('--claim-sha "$claim_sha"',workflow[probe:])
        self.assertIn('check_ready_candidate "$pr" "$expected_head"',workflow[probe:])

    def test_ref_inventory_timeout_and_failed_command_are_not_empty_inventory(self):
        for failure in (subprocess.TimeoutExpired("ls-remote",30),OSError("fixture network")):
            with self.subTest(failure=failure),patch.object(b.subprocess,"run",side_effect=failure) as run:
                with self.assertRaises(b.mh.GitHubError):
                    b.retained_prefix(Path("."),BASE,[PR1,PR2])
                self.assertEqual(run.call_count,1)
                self.assertEqual(run.call_args.kwargs["timeout"],30)
        with patch.object(b.subprocess,"run",return_value=subprocess.CompletedProcess([],1,"","fixture denied")):
            with self.assertRaises(b.mh.GitHubError):
                b.retained_prefix(Path("."),BASE,[PR1,PR2])

    def test_real_retained_one_pr_preview_green_is_reused_after_batch_widens(self):
        from tests.test_factory_merge_preview_reuse import prepared
        with tempfile.TemporaryDirectory() as tmp:
            work,base,first=prepared(Path(tmp))
            known={}
            launches=[]
            def dispatch(repo,sha,ref):
                if sha not in known:
                    launches.append(sha)
                    known[sha]="pending"
                return []
            def evaluate(repo,sha):
                return {"state":known.get(sha,"unverified")}
            clock=iter([0.,30.])
            timed=b.probe_prefix(
                work,"fixture/repo",base,[first],"original",timeout=30,interval=0,
                claim_sha=base,claim_pr=first.pr,refresh_fn=lambda *args:True,
                dispatch_fn=dispatch,evaluate_fn=evaluate,
                monotonic_fn=lambda:next(clock))
            self.assertEqual(timed.state,"timeout")
            self.assertEqual(launches,[timed.sha])
            widened=[first,PR2]
            resume=b.retained_prefix(work,base,widened)
            action=b.next_action(widened,{},resume_prefix=resume)
            self.assertEqual((resume,action.prefix_len),(1,1))
            known[timed.sha]="green"
            verdict=b.probe_prefix(
                work,"fixture/repo",base,widened[:action.prefix_len],"successor",
                timeout=30,interval=0,claim_sha=base,claim_pr=first.pr,
                refresh_fn=lambda *args:True,dispatch_fn=dispatch,evaluate_fn=evaluate)
            self.assertEqual((verdict.state,verdict.sha),("green",timed.sha))
            self.assertEqual(launches,[timed.sha])
            final=b.next_action(widened,{verdict.prefix_len:verdict.state},resume_prefix=resume)
            self.assertEqual((final.kind,final.landed_len),("land",1))

    def test_real_drain_step_passes_retained_prefix_to_planner_and_lands_only_it(self):
        from tests.test_factory_deploy_dispatch_after_merge import DRAINS, _merge_prs, _run_drain
        with tempfile.TemporaryDirectory() as tmp:
            calls=_run_drain(Path(tmp)/"retained",DRAINS[0],prs=3,retained_len=1)
        self.assertEqual(_merge_prs(calls),["100"])
        inventory=[c for c in calls if c.startswith("python3 retained-prefix")]
        probes=[c for c in calls if c.startswith("python3 probe")]
        self.assertEqual(len(inventory),1)
        self.assertEqual(len(probes),1)
        self.assertIn("--prefix-len 1 ",probes[0])
        self.assertTrue(all("--resume-prefix 1" in c for c in calls if c.startswith("python3 next")))
        self.assertEqual(len([c for c in calls if c.startswith("gh workflow run")]),1)

    def test_real_drain_step_refuses_unreadable_inventory_without_probe_or_merge(self):
        from tests.test_factory_deploy_dispatch_after_merge import DRAINS, _merge_prs, _run_drain
        with tempfile.TemporaryDirectory() as tmp:
            calls=_run_drain(Path(tmp)/"unreadable",DRAINS[0],prs=3,retained_error=True)
        self.assertFalse(_merge_prs(calls))
        self.assertFalse(any(c.startswith(("python3 probe","gh workflow run")) for c in calls))

    def test_legacy_single_path_untouched_and_invalid_resume_bounds_refused(self):
        self.assertEqual(b.next_action([PR1],{}).landed_len,1)
        self.assertIsNone(b.retained_prefix(Path("."),BASE,[PR1],git_fn=Mock(
            side_effect=AssertionError("single path needs no inventory"))))
        for n in (0,2,3):
            with self.subTest(n=n),self.assertRaises(ValueError):
                b.next_action([PR1,PR2],{},resume_prefix=n)


if __name__=="__main__":
    unittest.main(verbosity=2)
