// UNIST 갠트리 로봇팔 Unity 프로젝트를 기관 간 A2A 흐름에 잇는 스크립트입니다.
//
// Assets/A2A/ 폴더째 넣으면 Play할 때 스스로 붙습니다. 외부 DLL과 패키지는 쓰지 않습니다.
// 같은 PC의 UNIST Agent(파이썬)에 작업이 있는지 묻고, 작업자가 이 화면에서 승인한 경로만 실행합니다.
//
// 지키는 규칙 (갠트리 로봇팔 README 기준)
// - Test_FKIK, SpindleController, FKIKTest의 public 멤버만 쓰고, 메인 스레드에서만 부릅니다.
// - 단위는 mm, deg, mm/min입니다. 좌표는 작업 원점 기준이며 x는 로봇팔 앞쪽, y는 왼쪽, z는 위쪽입니다.
// - 이동 중에 다음 명령을 넣지 않습니다. 한 구간이 끝난 것을 확인하고 다음 구간을 보냅니다.
// - 원래 프로젝트에서는 같은 함수가 실제 장비로도 지령을 보냅니다. 이 스크립트는 장비 연결을 켜거나 끄지 못합니다.

using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Text;
using System.Threading;
using UnityEngine;
using UnityEngine.Rendering;
using UnityEngine.SceneManagement;

namespace TwinverseA2A
{
    [DefaultExecutionOrder(-1000)] // Test_FKIK보다 먼저 실행돼야 끼어든 명령을 움직이기 전에 알아챕니다.
    public class A2AUnistBridge : MonoBehaviour
    {
        [Header("UNIST Agent 주소 (같은 PC)")]
        public string serverUrl = "http://127.0.0.1:9003";
        [Header("비워 두면 씬에서 찾습니다")]
        public Test_FKIK robot;
        public SpindleController spindle;
        public FKIKTest model;

        public enum Step { Idle, Checking, Waiting, Approving, Running, Finishing }
        public enum Link { Unknown, Off, On }

        private const string Simulation = "unity_simulation", Machine = "machine_dry_run";
        private const float PollSeconds = 0.3f, LostSeconds = 5f, GiveUpSeconds = 60f, StallSeconds = 3f;
        private const float ReachToleranceMm = 0.5f, SameGantryMm = 0.02f, SameJointDeg = 0.005f, VerticalDeg = 0.1f, CheckStepMm = 2f;
        private const int ChecksPerFrame = 3, MaxTracePoints = 450, MaxCorners = 500;
        private static readonly Vector3 Down = new Vector3(0f, 0f, -1f);

        // ---- 화면과 시험 코드가 쓰는 상태 ----
        public Step CurrentStep { get; private set; } = Step.Idle;
        public Link MachineLink { get; private set; } = Link.Unknown;
        public bool OriginSet { get; private set; }
        public bool AreaClear { get; private set; }
        public string Notice { get; private set; } = "";
        public string LastResult { get; private set; } = "";
        public string RequestId => _job != null ? _job.request_id : "";
        public bool Connected => _heardAt > 0f && Time.realtimeSinceStartup - _heardAt < LostSeconds;

        // ---- 작업 ----
        private Job _job;
        private Vector3 _originTcp, _originGantry, _start;
        private float[] _startJoints;
        private readonly List<Vector3> _path = new List<Vector3>();
        private readonly List<Vector3> _samples = new List<Vector3>();
        private int _checked;
        private bool _pathReady;
        private float _minMargin;

        // ---- 실행 ----
        private int _segment, _expected;
        private float _elapsed, _stalled, _travelled, _total, _maxDeviation, _finalError, _spindleRpm, _nextTraceAt, _traceEvery;
        private bool _ran;
        private Vector3 _from;
        private readonly List<float> _trace = new List<float>();
        private int _traceSent;
        private LineRenderer _trail;

        // ---- 통신 ----
        private readonly Queue<Report> _outbox = new Queue<Report>();
        private Exchange _exchange;
        private float _nextSendAt, _heardAt, _finishedAt;
        private string _linkError = "";
        private readonly string _instance = Guid.NewGuid().ToString("N");

        [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.AfterSceneLoad)]
        private static void AutoStart()
        {
            SceneManager.sceneLoaded -= OnSceneLoaded;
            SceneManager.sceneLoaded += OnSceneLoaded;
            Attach();
        }

        private static void OnSceneLoaded(Scene scene, LoadSceneMode mode) { Attach(); }

        private static void Attach()
        {
            // 로봇이 없는 씬에는 붙지 않습니다. 직접 붙여 둔 것이 있으면 그것을 씁니다.
            if (FindObjectOfType<Test_FKIK>() == null || FindObjectOfType<A2AUnistBridge>() != null) return;
            new GameObject("A2A UNIST Bridge").AddComponent<A2AUnistBridge>();
        }

        private void Awake()
        {
            // 다른 창을 보고 있어도 정지 요청을 받을 수 있어야 합니다.
            Application.runInBackground = true;
            // 어댑터의 포트를 바꿨다면 Assets/A2A/agent_url.txt에 주소를 적습니다.
            string file = Path.Combine(Application.dataPath, "A2A/agent_url.txt");
            if (File.Exists(file)) serverUrl = File.ReadAllText(file).Trim();
        }

        private void Update()
        {
            if (robot == null) robot = FindObjectOfType<Test_FKIK>();
            if (spindle == null) spindle = FindObjectOfType<SpindleController>();
            if (model == null) model = FindObjectOfType<FKIKTest>();
            HandleReply();
            if (OriginSet && robot != null && Vector3.Distance(robot.CurrentGantryMm, _originGantry) > SameGantryMm && CurrentStep != Step.Running)
            {
                OriginSet = false;
                Notice = "갠트리가 움직여 작업 원점을 다시 정해야 합니다.";
            }
            if (CurrentStep == Step.Checking) CheckSome();
            else if (CurrentStep == Step.Waiting && (WhyNotCheck() != "" || !SamePose())) RestartCheck();
            else if (CurrentStep == Step.Running && !Connected) Abort("stopped", "어댑터와 연결이 끊겨 멈췄습니다.");
            SendNext();
        }

        // =====================================================================
        // 작업자가 하는 일
        // =====================================================================

        /// <summary>실제 장비가 연결돼 있는지 작업자가 알려 줍니다. 연결 자체를 바꾸지는 않습니다.</summary>
        public void SetMachineLink(bool on)
        {
            if (CurrentStep == Step.Approving || CurrentStep == Step.Running) return;
            MachineLink = on ? Link.On : Link.Off;
        }

        /// <summary>실제 장비 작업에서만 씁니다. 주변을 확인했다는 표시입니다.</summary>
        public void SetAreaClear(bool clear) { AreaClear = clear; }

        /// <summary>지금 공구 끝 위치를 경로의 (0, 0, 0)으로 정합니다.</summary>
        public bool SetOriginHere()
        {
            if (robot == null || CurrentStep == Step.Approving || CurrentStep == Step.Running) return false;
            if (robot.HasPendingMotion) { Notice = "로봇이 멈춘 뒤 눌러 주세요."; return false; }
            if (!ToolIsVertical()) { Notice = "공구가 수직이 아닙니다. 기울기를 0으로 되돌린 뒤 다시 누르세요."; return false; }
            _originTcp = robot.currentMathTCP;
            _originGantry = robot.CurrentGantryMm;
            OriginSet = true;
            Notice = "";
            if (CurrentStep == Step.Checking || CurrentStep == Step.Waiting) RestartCheck();
            return true;
        }

        public bool Approve()
        {
            string reason = WhyNotApprove();
            if (reason != "") { Notice = reason; return false; }
            Notice = "";
            CurrentStep = Step.Approving;
            // 승인 기록이 어댑터에 남은 것을 확인한 뒤(OnReported) 움직입니다.
            Tell("approved", "");
            return true;
        }

        public bool Reject()
        {
            if (CurrentStep != Step.Checking && CurrentStep != Step.Waiting) return false;
            Finish("rejected", "작업자가 거절했습니다.");
            return true;
        }

        public bool Stop()
        {
            if (CurrentStep != Step.Running) return false;
            Abort("stopped", "작업자가 중지했습니다.");
            return true;
        }

        public string WhyNotApprove()
        {
            if (CurrentStep != Step.Waiting) return "경로 검사가 끝나지 않았습니다.";
            if (MachineLink == Link.Unknown) return "실제 장비 연결 상태를 먼저 고르세요.";
            if (_job.execution_mode == Simulation && MachineLink == Link.On) return "트윈 전용 작업입니다. 장비 연결을 끊고 '꺼짐'을 고르세요.";
            if (_job.execution_mode == Machine && MachineLink == Link.Off) return "실제 장비 작업인데 장비 연결이 꺼져 있습니다.";
            if (_job.execution_mode == Machine && !AreaClear) return "주변 확인란을 먼저 체크하세요.";
            return Connected ? "" : "어댑터와 연결이 끊겼습니다.";
        }

        // =====================================================================
        // 받은 작업 검사
        // =====================================================================

        private void Accept(Job job)
        {
            _job = job;
            _outbox.Clear();
            _trace.Clear();
            _traceSent = 0;
            _ran = false;
            _spindleRpm = 0f;
            _finalError = -1f;
            _travelled = _total = 0f;
            AreaClear = false;
            LastResult = "";
            if (_trail != null) _trail.positionCount = 0;
            CurrentStep = Step.Checking;
            string problem = Problem(job);
            if (problem != "") { Finish("failed", problem); return; }
            RestartCheck();
            DrawPlan();
            Tell("checking", "");
        }

        private string Problem(Job job)
        {
            if (robot == null) return "씬에서 Test_FKIK를 찾지 못했습니다.";
            if (job.targets == null || job.targets.Length < 2 || !IsPoint(job.min_position) || !IsPoint(job.max_position)) return "작업 형식이 맞지 않습니다.";
            if (job.execution_mode != Simulation && job.execution_mode != Machine) return "모르는 실행 방식입니다: " + job.execution_mode;
            if (!(job.feed_rate_mm_min > 0f && job.feed_rate_mm_min <= job.max_feed_mm_min)) return "이송속도가 상한을 넘습니다.";
            if (!(job.spindle_command_rpm >= 0f && job.spindle_command_rpm <= job.max_spindle_rpm)) return "스핀들 회전수가 상한을 넘습니다.";
            foreach (Target target in job.targets)
                if (!IsPoint(target.position) || !Inside(ToVector(target.position), 0.01f)) return "작업 범위를 벗어난 경로점이 있습니다: " + target.target_id;
            return "";
        }

        private bool Inside(Vector3 p, float margin)
        {
            for (int i = 0; i < 3; i++)
                if (p[i] < _job.min_position[i] - margin || p[i] > _job.max_position[i] + margin) return false;
            return true;
        }

        private string WhyNotCheck()
        {
            if (robot == null) return "씬에서 Test_FKIK를 찾지 못했습니다.";
            if (robot.HasPendingMotion) return "로봇이 움직이는 중입니다. 멈추면 검사합니다.";
            if (!OriginSet) return "공구를 시작할 위치로 옮기고 '현재 위치를 작업 원점으로'를 누르세요.";
            if (!Inside(robot.currentMathTCP - _originTcp, 1f)) return "공구가 작업 원점에서 너무 멉니다. 원점 근처로 옮기거나 원점을 다시 정하세요.";
            return "";
        }

        /// <summary>검사할 때와 관절각이 같은지 봅니다. 공구만 기울인 경우도 알아챕니다.</summary>
        private bool SamePose()
        {
            float[] now = robot.CurrentMotorAnglesDeg();
            for (int i = 0; i < now.Length; i++)
                if (Mathf.Abs(now[i] - _startJoints[i]) > SameJointDeg) return false;
            return true;
        }

        private bool ToolIsVertical()
        {
            // 공구 방향을 읽는 함수가 없어, 같은 위치에서 수직일 때의 관절각과 지금 관절각을 비교합니다.
            Test_FKIK.RobotTargetEvaluation e = robot.EvaluateRobotTarget(robot.currentMathTCP, Down);
            if (!e.valid || e.motorAnglesDeg == null) return false;
            float[] now = robot.CurrentMotorAnglesDeg();
            for (int i = 0; i < now.Length; i++)
                if (Mathf.Abs(now[i] - e.motorAnglesDeg[i]) > VerticalDeg) return false;
            return true;
        }

        private void RestartCheck()
        {
            CurrentStep = Step.Checking;
            _pathReady = false;
            _checked = 0;
            _minMargin = float.MaxValue;
        }

        private void BuildPath()
        {
            _path.Clear();
            _samples.Clear();
            _start = robot.currentMathTCP;
            _startJoints = robot.CurrentMotorAnglesDeg();
            Vector3 here = _start - _originTcp, first = ToVector(_job.targets[0].position);
            // 먼저 똑바로 위로 올라간 다음 첫 점 위로 옮겨 갑니다.
            float height = Mathf.Max(here.z, first.z);
            AddPoint(new Vector3(here.x, here.y, height));
            AddPoint(new Vector3(first.x, first.y, height));
            foreach (Target target in _job.targets) AddPoint(ToVector(target.position));
            _total = 0f;
            Vector3 from = _start;
            foreach (Vector3 to in _path)
            {
                float length = Vector3.Distance(from, to);
                int count = Mathf.Max(1, Mathf.CeilToInt(length / CheckStepMm));
                for (int i = 1; i <= count; i++) _samples.Add(Vector3.Lerp(from, to, (float)i / count));
                _total += length;
                from = to;
            }
            _pathReady = true;
        }

        private void AddPoint(Vector3 local)
        {
            Vector3 point = _originTcp + local, last = _path.Count > 0 ? _path[_path.Count - 1] : _start;
            if (Vector3.Distance(point, last) > 0.001f) _path.Add(point);
        }

        private void CheckSome()
        {
            string wait = WhyNotCheck();
            if (wait != "") { Notice = wait; _pathReady = false; return; }
            if (!_pathReady || !SamePose())
            {
                RestartCheck();
                if (!ToolIsVertical()) { Notice = "공구가 기울어져 있습니다. 수직으로 되돌리면 검사합니다."; return; }
                BuildPath();
            }
            if (_checked < 0) return; // 도달할 수 없는 점이 있어 작업자가 원점을 옮기기를 기다립니다.
            Notice = "";
            for (int n = 0; n < ChecksPerFrame && _checked < _samples.Count; n++, _checked++)
            {
                Test_FKIK.RobotTargetEvaluation e = robot.EvaluateRobotTarget(_samples[_checked], Down);
                if (!e.valid || !e.reachable)
                {
                    Vector3 p = _samples[_checked] - _originTcp;
                    Notice = "로봇팔이 닿지 않는 점이 있습니다: " + Text(p) + " mm. 작업 원점을 옮기거나 거절하세요.";
                    Tell("checking", Notice);
                    _checked = -1;
                    return;
                }
                _minMargin = Mathf.Min(_minMargin, e.minJointMarginDeg);
            }
            if (_checked < _samples.Count) return;
            CurrentStep = Step.Waiting;
            Tell("waiting_approval", "");
        }

        // =====================================================================
        // 실행
        // =====================================================================

        private void StartRun()
        {
            if (WhyNotCheck() != "" || !SamePose())
            {
                Finish("failed", "승인한 뒤 로봇 위치나 작업 원점이 바뀌어 시작하지 않았습니다.");
                return;
            }
            _segment = -1;
            _expected = 0;
            _elapsed = _stalled = _travelled = _maxDeviation = _nextTraceAt = 0f;
            _traceEvery = Mathf.Max(0.1f, _total / (_job.feed_rate_mm_min / 60f) / MaxTracePoints);
            _from = robot.currentMathTCP;
            _ran = true;
            if (_job.spindle_command_rpm > 0f && spindle != null)
            {
                spindle.CommandStartSpindle(_job.spindle_command_rpm);
                _spindleRpm = Mathf.Abs(spindle.CommandedSignedRpm);
            }
            CurrentStep = Step.Running;
            Tell("running", "");
        }

        private void FixedUpdate()
        {
            if (CurrentStep != Step.Running) return;
            if (robot == null) { Abort("failed", "실행 중 로봇 오브젝트가 사라졌습니다."); return; }
            Vector3 tcp = robot.currentMathTCP;
            int pending = robot.PendingMotionCount;
            _elapsed += Time.fixedDeltaTime;
            Track(tcp, pending == 0 && _segment >= 0);

            if (Vector3.Distance(robot.CurrentGantryMm, _originGantry) > SameGantryMm) { Abort("stopped", "실행 중 갠트리가 움직여 멈췄습니다."); return; }
            // Test_FKIK은 FixedUpdate마다 경로점을 하나씩 씁니다. 그 밖의 변화는 다른 명령이 끼어든 것입니다.
            if (pending > _expected || (pending > 0 && pending < _expected - 1)) { Abort("stopped", "실행 중 다른 이동 명령이 들어와 멈췄습니다."); return; }
            if (pending > 0)
            {
                _stalled = pending == _expected ? _stalled + Time.fixedDeltaTime : 0f;
                _expected = pending;
                if (_stalled > StallSeconds) Abort("stopped", "로봇이 움직이지 않아 멈췄습니다. 일시정지 상태인지 확인하세요.");
                return;
            }

            if (_segment >= 0)
            {
                float error = Vector3.Distance(tcp, _path[_segment]);
                if (error > ReachToleranceMm)
                {
                    Abort("stopped", string.Format("경로 중간에 멈췄습니다(다음 점까지 {0:F1} mm). 다른 화면에서 정지를 눌렀는지 확인하세요.", error));
                    return;
                }
                _travelled += Vector3.Distance(_from, _path[_segment]);
                _finalError = error;
                _from = _path[_segment];
            }
            _segment++;
            if (_segment >= _path.Count) { Complete(); return; }

            Vector3 target = _path[_segment];
            Test_FKIK.MoveDryRun dry = robot.DryRunLinearDelta(target - tcp, false);
            if (!dry.ok) { Abort("failed", "이동 직전 검사에서 걸렸습니다: " + dry.reason); return; }
            bool whole = robot.MoveCoordinatedTo(target, Down, _originGantry, _job.feed_rate_mm_min);
            if (!whole || robot.LastPathTruncated) { Abort("failed", "관절 제한 때문에 경로가 잘려 멈췄습니다."); return; }
            _expected = robot.PendingMotionCount;
            _stalled = 0f;
        }

        private void Track(Vector3 tcp, bool arrived)
        {
            if (_segment >= 0 && _segment < _path.Count)
                _maxDeviation = Mathf.Max(_maxDeviation, DistanceToSegment(tcp, _from, _path[_segment]));
            // 도착한 점은 때가 아니어도 남깁니다. 그러지 않으면 그림에서 모서리가 잘려 보입니다.
            if (_elapsed < _nextTraceAt && !(arrived && _path.Count <= MaxCorners)) return;
            _nextTraceAt = _elapsed + _traceEvery;
            AddTrace(tcp);
        }

        private void AddTrace(Vector3 tcp)
        {
            if (_trace.Count >= 4 && _trace[_trace.Count - 4] == _elapsed) return; // 같은 순간을 두 번 남기지 않습니다.
            Vector3 p = tcp - _originTcp;
            _trace.Add(_elapsed); _trace.Add(p.x); _trace.Add(p.y); _trace.Add(p.z);
            if (model == null || model.TCP == null) return;
            if (_trail == null)
            {
                _trail = new GameObject("A2A 지나온 경로").AddComponent<LineRenderer>();
                _trail.positionCount = 0; // 새 LineRenderer에는 점 두 개가 이미 들어 있습니다.
                _trail.material = new Material(Shader.Find("Hidden/Internal-Colored"));
                _trail.material.SetInt("_ZTest", (int)CompareFunction.Always); // 공구에 가려도 보이게 합니다.
                _trail.material.SetInt("_ZWrite", 0);
                _trail.startColor = _trail.endColor = new Color(0.1f, 0.75f, 1f);
                _trail.useWorldSpace = true;
            }
            // 멀리서 봐도 선이 끊겨 보이지 않게 한 화소쯤의 굵기를 지킵니다.
            Camera view = Camera.main;
            if (view != null) _trail.widthMultiplier = Mathf.Max(0.0012f, Vector3.Distance(view.transform.position, model.TCP.transform.position) / Mathf.Max(1, Screen.height));
            _trail.positionCount++;
            _trail.SetPosition(_trail.positionCount - 1, model.TCP.transform.position);
        }

        private void Complete()
        {
            AddTrace(robot.currentMathTCP);
            if (spindle != null) spindle.CommandStopSpindle();
            Finish("completed", MachineLink == Link.On
                ? "지령을 모두 보냈습니다. 실제 장비가 끝까지 갔는지는 현장에서 확인하세요."
                : "트윈이 경로를 끝까지 실행했습니다.");
        }

        private void Abort(string phase, string reason)
        {
            if (robot != null) { robot.StopQueuedMotion(); AddTrace(robot.currentMathTCP); }
            if (spindle != null) spindle.CommandStopSpindle();
            Finish(phase, reason);
        }

        private void Finish(string phase, string message)
        {
            Tell(phase, message);
            CurrentStep = Step.Finishing;
            _finishedAt = Time.realtimeSinceStartup;
            LastResult = _job.request_id + "\n" + message;
            Notice = "";
        }

        private void Forget()
        {
            _job = null;
            _outbox.Clear();
            CurrentStep = Step.Idle;
        }

        private float Progress()
        {
            if (!_ran || _total <= 0f) return 0f;
            float inSegment = CurrentStep == Step.Running && robot != null ? Vector3.Distance(_from, robot.currentMathTCP) : 0f;
            return Mathf.Clamp01((_travelled + inSegment) / _total);
        }

        private void OnDisable()
        {
            if (_job == null) return;
            if (CurrentStep == Step.Running)
            {
                if (robot != null) robot.StopQueuedMotion();
                if (spindle != null) spindle.CommandStopSpindle();
            }
            // Play가 끝나기 전에 짧게 한 번 알립니다. 실패해도 어댑터가 끊긴 것을 스스로 알아챕니다.
            Report last = _outbox.Count > 0 && CurrentStep == Step.Finishing ? _outbox.ToArray()[_outbox.Count - 1] : MakeReport("stopped", "Unity Play가 끝나 멈췄습니다.");
            Call(serverUrl.TrimEnd('/') + "/bridge/report", JsonUtility.ToJson(last), 700, new Exchange());
            _job = null;
        }

        // =====================================================================
        // 통신: 스레드 풀에서 보내고, 답은 메인 스레드의 Update에서 처리합니다.
        // =====================================================================

        [Serializable] private class Target { public string target_id = "", role = ""; public float[] position; }

        [Serializable] private class Job
        {
            public string request_id = "", global_task_id = "", report_key = "", execution_mode = "", path_id = "", notes = "";
            public float feed_rate_mm_min, spindle_speed_rpm, spindle_command_rpm, path_length_mm, max_feed_mm_min, max_spindle_rpm;
            public float[] min_position, max_position;
            public Target[] targets;
        }

        [Serializable] private class PollReply { public bool stop, has_job; public string stop_reason = ""; public Job job; }

        [Serializable] private class ReportReply { public bool ok, stop; public string message = ""; }

        [Serializable] private class Report
        {
            public string report_key, phase, message, executor = "unity";
            public bool machine_connected;
            // 아직 모르는 값은 -1로 보냅니다.
            public float progress, travelled_mm, max_deviation_mm, final_error_mm, min_joint_margin_deg, spindle_commanded_rpm, executed_seconds;
            public float[] origin_tcp_mm, gantry_mm, trace;
            public int trace_offset;
        }

        private sealed class Exchange { public Report report; public string body, error; public volatile bool done; }

        private Report MakeReport(string phase, string message)
        {
            int from = _traceSent * 4;
            return new Report
            {
                report_key = _job.report_key, phase = phase, message = message, machine_connected = MachineLink == Link.On,
                progress = phase == "completed" ? 1f : Progress(),
                travelled_mm = _ran ? Progress() * _total : -1f,
                max_deviation_mm = _ran ? _maxDeviation : -1f,
                final_error_mm = _ran ? _finalError : -1f,
                executed_seconds = _ran ? _elapsed : -1f,
                min_joint_margin_deg = _minMargin < 1e6f ? _minMargin : -1f,
                spindle_commanded_rpm = _spindleRpm,
                origin_tcp_mm = OriginSet ? ToArray(_originTcp) : new float[0],
                gantry_mm = OriginSet ? ToArray(_originGantry) : new float[0],
                trace_offset = _traceSent,
                trace = _trace.GetRange(from, _trace.Count - from).ToArray(),
            };
        }

        private void Tell(string phase, string message) { _outbox.Enqueue(MakeReport(phase, message)); }

        private void SendNext()
        {
            if (_exchange != null) return;
            float now = Time.realtimeSinceStartup;
            bool urgent = _outbox.Count > 0 && _linkError == "";
            if (!urgent && now < _nextSendAt) return;
            _nextSendAt = now + PollSeconds;
            Report report = _outbox.Count > 0 ? _outbox.Peek() : CurrentStep == Step.Running ? MakeReport("running", "") : null;
            string url = serverUrl.TrimEnd('/') + "/bridge/" + (report != null ? "report" : string.Format(
                "job?scene={0}&phase={1}&request_id={2}&instance={3}", Uri.EscapeDataString(SceneManager.GetActiveScene().name), CurrentStep, Uri.EscapeDataString(RequestId), _instance));
            string json = report != null ? JsonUtility.ToJson(report) : null;
            var exchange = new Exchange { report = report };
            _exchange = exchange;
            ThreadPool.QueueUserWorkItem(_ => Call(url, json, 2000, exchange));
        }

        private static void Call(string url, string json, int timeoutMs, Exchange exchange)
        {
            try
            {
                var request = (HttpWebRequest)WebRequest.Create(url);
                request.Proxy = null;
                request.Timeout = request.ReadWriteTimeout = timeoutMs;
                request.ServicePoint.Expect100Continue = false;
                if (json != null)
                {
                    byte[] bytes = Encoding.UTF8.GetBytes(json);
                    request.Method = "POST";
                    request.ContentType = "application/json";
                    request.ContentLength = bytes.Length;
                    using (Stream stream = request.GetRequestStream()) stream.Write(bytes, 0, bytes.Length);
                }
                using (WebResponse response = request.GetResponse()) exchange.body = ReadBody(response);
            }
            catch (WebException e) when (e.Response != null)
            {
                // 409는 어댑터가 보고를 받지 않은 것이며, 본문에 이유가 있습니다.
                bool refused = ((HttpWebResponse)e.Response).StatusCode == HttpStatusCode.Conflict;
                string body = ReadBody(e.Response);
                if (refused) exchange.body = body; else exchange.error = e.Message;
            }
            catch (Exception e) { exchange.error = e.Message; }
            exchange.done = true;
        }

        private static string ReadBody(WebResponse response)
        {
            using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8)) return reader.ReadToEnd();
        }

        private void HandleReply()
        {
            Exchange exchange = _exchange;
            if (exchange == null || !exchange.done) return;
            _exchange = null;
            try
            {
                if (exchange.error == null && string.IsNullOrEmpty(exchange.body)) exchange.error = "빈 답을 받았습니다.";
                if (exchange.error == null)
                {
                    if (exchange.report == null)
                    {
                        var reply = JsonUtility.FromJson<PollReply>(exchange.body);
                        _heardAt = Time.realtimeSinceStartup;
                        _linkError = "";
                        OnPoll(reply);
                    }
                    else
                    {
                        var reply = JsonUtility.FromJson<ReportReply>(exchange.body);
                        _heardAt = Time.realtimeSinceStartup;
                        _linkError = "";
                        OnReported(exchange.report, reply);
                    }
                    return;
                }
            }
            catch (ArgumentException e) { exchange.error = "답을 읽을 수 없습니다: " + e.Message; }
            _linkError = exchange.error;
            if (CurrentStep == Step.Finishing && Time.realtimeSinceStartup - _finishedAt > GiveUpSeconds)
            {
                LastResult += "\n(어댑터에 결과를 보내지 못했습니다)";
                Forget();
            }
        }

        private void OnPoll(PollReply reply)
        {
            if (_job == null)
            {
                if (reply.has_job && reply.job != null && !string.IsNullOrEmpty(reply.job.request_id)) Accept(reply.job);
            }
            else if (reply.stop && (CurrentStep == Step.Checking || CurrentStep == Step.Waiting)) Finish("stopped", reply.stop_reason);
        }

        private void OnReported(Report report, ReportReply reply)
        {
            if (_job == null || report.report_key != _job.report_key) return;
            if (_outbox.Count > 0 && _outbox.Peek() == report) _outbox.Dequeue();
            _traceSent = Mathf.Max(_traceSent, report.trace_offset + report.trace.Length / 4);
            if (report.phase == "completed" || report.phase == "stopped" || report.phase == "rejected" || report.phase == "failed") { Forget(); return; }
            if (CurrentStep == Step.Finishing) return; // 끝났다는 보고가 뒤에 있습니다.
            if (reply.stop || !reply.ok)
            {
                string reason = string.IsNullOrEmpty(reply.message) ? "어댑터가 중지를 요청했습니다." : reply.message;
                if (CurrentStep == Step.Running) Abort("stopped", reason); else Finish("stopped", reason);
            }
            else if (report.phase == "approved" && CurrentStep == Step.Approving) StartRun();
        }

        // =====================================================================
        // 화면
        // =====================================================================

        private const int PlotWidth = 560, PlotHeight = 280;
        private const float WindowWidth = 340f, FitHeight = 580f; // 이 높이의 화면에서 배율이 1입니다.
        private Rect _window = new Rect(-1f, 12f, WindowWidth, 0f);
        private float _scale;
        private Font _font;
        private GUIStyle _windowStyle, _text, _small, _title, _warn, _button, _check;
        private Texture2D _plan, _dot, _dark, _plain, _hover, _chosen;

        private float Px(float value) { return Mathf.Round(value * _scale); }

        private void OnGUI()
        {
            Event e = Event.current;
            // Game 창 크기에 맞춰 글자와 칸을 함께 키우거나 줄여, 승인·중지 버튼이 잘리지 않게 합니다.
            float scale = Mathf.Clamp(Mathf.Min(Screen.height / FitHeight, Screen.width * 0.46f / WindowWidth), 0.7f, 4f);
            if (_windowStyle == null || (e.type == EventType.Layout && Mathf.Abs(scale - _scale) > 0.01f))
            {
                _scale = scale;
                MakeStyles();
                _window.x = -1f;
            }
            if (CurrentStep == Step.Running && e.type == EventType.KeyDown && e.keyCode == KeyCode.Escape) { Stop(); e.Use(); }
            _window.width = Px(WindowWidth);
            if (_window.x < 0f) { _window.x = Screen.width - _window.width - Px(10f); _window.y = Px(10f); }
            if (e.type == EventType.Layout) _window.height = 0f; // 내용에 맞춰 높이를 다시 정합니다.
            _window = GUILayout.Window(90031, _window, DrawWindow, "기관 연동 (A2A)", _windowStyle);
            _window.x = Mathf.Clamp(_window.x, 0f, Mathf.Max(0f, Screen.width - _window.width));
            _window.y = Mathf.Clamp(_window.y, Mathf.Min(0f, Screen.height - _window.height), Mathf.Max(0f, Screen.height - Px(40f)));
        }

        private void DrawWindow(int id)
        {
            GUILayout.Label(Connected ? "● UNIST Agent 연결됨" : "○ UNIST Agent를 찾는 중 (" + serverUrl + ")", Connected ? _text : _warn);

            GUILayout.BeginHorizontal();
            GUILayout.Label("1. 실제 장비 연결", _title, GUILayout.Width(Px(112f)));
            GUI.enabled = CurrentStep != Step.Approving && CurrentStep != Step.Running;
            if (GUILayout.Toggle(MachineLink == Link.Off, "꺼짐 (트윈만)", _button) && MachineLink != Link.Off) SetMachineLink(false);
            if (GUILayout.Toggle(MachineLink == Link.On, "켜짐", _button) && MachineLink != Link.On) SetMachineLink(true);
            GUI.enabled = true;
            GUILayout.EndHorizontal();
            if (MachineLink == Link.Unknown) GUILayout.Label("지금 상태를 그대로 고르세요. 여기서 골라도 장비 연결은 바뀌지 않습니다.", _small);

            GUILayout.BeginHorizontal();
            GUILayout.Label("2. 작업 원점", _title, GUILayout.Width(Px(112f)));
            GUI.enabled = robot != null && CurrentStep != Step.Approving && CurrentStep != Step.Running;
            if (GUILayout.Button("현재 위치를 작업 원점으로", _button)) SetOriginHere();
            GUI.enabled = true;
            GUILayout.EndHorizontal();
            GUILayout.Label(OriginSet ? "TCP " + Text(_originTcp) + " / 갠트리 " + Text(_originGantry) : "아직 정하지 않았습니다. 경로는 이 높이 아래로 내려가지 않습니다.", _small);

            GUILayout.Label("3. 받은 작업", _title);
            if (_job != null) DrawJob();
            else GUILayout.Label("요청을 기다리고 있습니다.", _text);
            if (Notice != "") GUILayout.Label(Notice, _warn);
            if (LastResult != "") GUILayout.Label((CurrentStep == Step.Finishing ? "결과 보내는 중: " : "지난 작업: ") + LastResult, _small);
            GUI.DragWindow(new Rect(0f, 0f, 10000f, Px(26f)));
        }

        private void DrawJob()
        {
            GUILayout.Label(_job.request_id, _text);
            GUILayout.Label((_job.execution_mode == Machine ? "실제 장비 비접촉 실행" : "트윈 실행") + string.Format(
                " · {0:F0} mm · 약 {1:F0}초 · F{2:F0} · S{3:F0}", _pathReady ? _total : _job.path_length_mm,
                (_pathReady ? _total : _job.path_length_mm) / _job.feed_rate_mm_min * 60f, _job.feed_rate_mm_min, _job.spindle_speed_rpm), _text);
            if (_job.spindle_command_rpm < _job.spindle_speed_rpm) GUILayout.Label("실제 장비에서는 스핀들을 돌리지 않습니다.", _small);
            if (!string.IsNullOrEmpty(_job.notes)) GUILayout.Label(_job.notes, _small);
            if (_plan != null)
            {
                float width = Px(WindowWidth - 60f), ratio = width / PlotWidth, dot = Px(7f);
                Rect area = GUILayoutUtility.GetRect(width, PlotHeight * ratio, GUILayout.ExpandWidth(false));
                area.x += Px(16f);
                GUI.DrawTexture(area, _plan);
                if (OriginSet && robot != null)
                {
                    Vector2 p = ToPlot(robot.currentMathTCP - _originTcp);
                    if (p.x >= 0f && p.x <= PlotWidth && p.y >= 0f && p.y <= PlotHeight)
                        GUI.DrawTexture(new Rect(area.x + p.x * ratio - dot / 2f, area.y + (PlotHeight - p.y) * ratio - dot / 2f, dot, dot), _dot);
                }
                GUILayout.Label("위에서 본 경로 (가로 X, 세로 Y) · 노란 점이 지금 공구", _small);
            }
            switch (CurrentStep)
            {
                case Step.Checking:
                    if (_pathReady && _checked >= 0) GUILayout.Label(string.Format("도달 검사 {0:F0}%", 100f * _checked / Mathf.Max(1, _samples.Count)), _text);
                    if (GUILayout.Button("거절", _button)) Reject();
                    break;
                case Step.Waiting:
                    GUILayout.Label(string.Format("도달 검사 통과 · 관절 여유 {0:F1}도", _minMargin), _text);
                    if (_job.execution_mode == Machine) SetAreaClear(GUILayout.Toggle(AreaClear, (AreaClear ? "■" : "□") + " 공구가 시편에서 떨어져 있고, 비상정지 담당자가 있습니다.", _check));
                    string reason = WhyNotApprove();
                    GUILayout.BeginHorizontal();
                    GUI.enabled = reason == "";
                    if (GUILayout.Button("승인하고 실행", _button)) Approve();
                    GUI.enabled = true;
                    if (GUILayout.Button("거절", _button)) Reject();
                    GUILayout.EndHorizontal();
                    if (reason != "") GUILayout.Label(reason, _warn);
                    break;
                case Step.Approving:
                    GUILayout.Label("승인을 기록하고 있습니다.", _text);
                    break;
                case Step.Running:
                    GUILayout.Label(string.Format("실행 중 {0:F0}% · {1:F0}초", 100f * Progress(), _elapsed), _text);
                    if (GUILayout.Button("중지 (Esc)", _button)) Stop();
                    break;
            }
        }

        private void MakeStyles()
        {
            if (_font == null) _font = Font.CreateDynamicFontFromOSFont(new[] { "Malgun Gothic", "맑은 고딕", "Arial" }, 13);
            if (_dark == null)
            {
                _dark = Fill(new Color(0.10f, 0.12f, 0.15f, 0.96f));
                _plain = Fill(new Color(0.24f, 0.29f, 0.36f));
                _hover = Fill(new Color(0.31f, 0.38f, 0.47f));
                _chosen = Fill(new Color(0.12f, 0.45f, 0.72f));
                _dot = Fill(new Color(1f, 0.85f, 0.2f));
            }
            int normal = (int)Px(13f), small = (int)Px(11f), edge = (int)Px(12f), gap = (int)Px(3f);
            var none = new RectOffset(0, 0, 0, 0);
            _windowStyle = new GUIStyle(GUI.skin.window) { font = _font, fontSize = normal, padding = new RectOffset(edge, edge, (int)Px(28f), edge), border = none, contentOffset = new Vector2(0f, -Px(20f)) };
            foreach (GUIStyleState state in new[] { _windowStyle.normal, _windowStyle.onNormal }) { state.background = _dark; state.textColor = Color.white; }
            _text = new GUIStyle(GUI.skin.label) { font = _font, fontSize = normal, wordWrap = true, padding = none, margin = new RectOffset(gap, gap, gap, gap) };
            _text.normal.textColor = Color.white;
            _small = new GUIStyle(_text) { fontSize = small };
            _small.normal.textColor = new Color(0.74f, 0.79f, 0.85f);
            _title = new GUIStyle(_text) { fontStyle = FontStyle.Bold, margin = new RectOffset(gap, gap, (int)Px(9f), gap) };
            _warn = new GUIStyle(_text);
            _warn.normal.textColor = new Color(1f, 0.76f, 0.35f);
            _button = new GUIStyle(GUI.skin.button) { font = _font, fontSize = normal, fixedHeight = Px(26f), border = none, padding = new RectOffset(gap, gap, 0, 0), margin = new RectOffset(gap, gap, (int)Px(5f), gap) };
            foreach (GUIStyleState state in new[] { _button.normal, _button.focused }) { state.background = _plain; state.textColor = Color.white; }
            foreach (GUIStyleState state in new[] { _button.hover, _button.active }) { state.background = _hover; state.textColor = Color.white; }
            foreach (GUIStyleState state in new[] { _button.onNormal, _button.onHover, _button.onActive, _button.onFocused }) { state.background = _chosen; state.textColor = Color.white; }
            _check = new GUIStyle(_button) { fontSize = small, fixedHeight = 0f, wordWrap = true, alignment = TextAnchor.MiddleLeft, padding = new RectOffset((int)Px(8f), gap, (int)Px(5f), (int)Px(5f)) };
        }

        private void DrawPlan()
        {
            if (_plan == null) _plan = new Texture2D(PlotWidth, PlotHeight, TextureFormat.RGBA32, false) { wrapMode = TextureWrapMode.Clamp };
            var pixels = new Color32[PlotWidth * PlotHeight];
            var back = new Color32(18, 22, 28, 255);
            for (int i = 0; i < pixels.Length; i++) pixels[i] = back;
            var frame = new Color32(70, 80, 92, 255);
            Vector3 low = ToVector(_job.min_position), high = ToVector(_job.max_position);
            DrawLine(pixels, low, new Vector3(high.x, low.y), frame);
            DrawLine(pixels, new Vector3(high.x, low.y), high, frame);
            DrawLine(pixels, high, new Vector3(low.x, high.y), frame);
            DrawLine(pixels, new Vector3(low.x, high.y), low, frame);
            float bottom = float.MaxValue;
            foreach (Target target in _job.targets) bottom = Mathf.Min(bottom, target.position[2]);
            for (int i = 1; i < _job.targets.Length; i++)
            {
                Vector3 a = ToVector(_job.targets[i - 1].position), b = ToVector(_job.targets[i].position);
                bool working = a.z < bottom + 0.01f && b.z < bottom + 0.01f;
                DrawLine(pixels, a, b, working ? new Color32(60, 190, 255, 255) : new Color32(120, 130, 142, 255));
            }
            _plan.SetPixels32(pixels);
            _plan.Apply();
        }

        private Vector2 ToPlot(Vector3 p)
        {
            const float margin = 16f;
            float x = (p.x - _job.min_position[0]) / (_job.max_position[0] - _job.min_position[0]);
            float y = (p.y - _job.min_position[1]) / (_job.max_position[1] - _job.min_position[1]);
            return new Vector2(margin + x * (PlotWidth - 1 - 2f * margin), margin + y * (PlotHeight - 1 - 2f * margin));
        }

        private void DrawLine(Color32[] pixels, Vector3 from, Vector3 to, Color32 color)
        {
            Vector2 a = ToPlot(from), b = ToPlot(to);
            int count = Mathf.Max(1, Mathf.CeilToInt(Vector2.Distance(a, b)));
            for (int i = 0; i <= count; i++)
            {
                Vector2 p = Vector2.Lerp(a, b, (float)i / count);
                int x = Mathf.RoundToInt(p.x), y = Mathf.RoundToInt(p.y);
                if (x >= 0 && x < PlotWidth && y >= 0 && y < PlotHeight) pixels[y * PlotWidth + x] = color;
            }
        }

        // ---- 작은 도우미 ----

        private static Texture2D Fill(Color color)
        {
            var texture = new Texture2D(1, 1) { hideFlags = HideFlags.HideAndDontSave };
            texture.SetPixel(0, 0, color);
            texture.Apply();
            return texture;
        }

        private static bool IsPoint(float[] v) { return v != null && v.Length == 3; }
        private static Vector3 ToVector(float[] v) { return new Vector3(v[0], v[1], v[2]); }
        private static float[] ToArray(Vector3 v) { return new[] { v.x, v.y, v.z }; }
        private static string Text(Vector3 v) { return string.Format("({0:F1}, {1:F1}, {2:F1})", v.x, v.y, v.z); }

        private static float DistanceToSegment(Vector3 p, Vector3 a, Vector3 b)
        {
            Vector3 along = b - a;
            float t = along.sqrMagnitude > 1e-9f ? Mathf.Clamp01(Vector3.Dot(p - a, along) / along.sqrMagnitude) : 0f;
            return Vector3.Distance(p, a + along * t);
        }
    }
}
