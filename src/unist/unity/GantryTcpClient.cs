// Unity 2022.3. 통신, JSON 변환, 기존 메인 스레드 함수 호출만 담당합니다.
// 작업 순서, 좌표 변환, 승인, 진행률과 결과 처리는 외부 Python 에이전트에 있습니다.
using System;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using UnityEngine;
using UnityEngine.SceneManagement;

[DefaultExecutionOrder(-10000)]
public sealed class GantryTcpClient : MonoBehaviour
{
    #pragma warning disable 0649 // 요청 필드는 JsonUtility가 채웁니다.
    [Serializable] sealed class Session { public string token; }
    [Serializable] sealed class Hello
    {
        public int v = 1;
        public string role = "unity", executor = "unity", token, scene;
    }
    [Serializable] sealed class Call
    {
        public int id, samples;
        public string op;
        public float[] target, direction, gantry, delta;
        public float feed, rpm;
    }
    [Serializable] sealed class Reply
    {
        public int id, pending;
        public bool ok, paused, truncated, reachable;
        public float[] tcp, gantry, motors, solution;
        public float rpm, fixed_dt, margin;
        public string error;
    }
    #pragma warning restore 0649

    const int Limit = 65536;
    static readonly UTF8Encoding Utf8 = new UTF8Encoding(false, true);
    readonly object gate = new object();
    readonly AutoResetEvent answered = new AutoResetEvent(false);
    Test_FKIK robot;
    SpindleController spindle;
    string sceneName, sessionFile;
    int port = 9103;
    TcpClient socket;
    volatile bool closing, disconnected;
    bool ownsMotion;
    string incoming, outgoing;

    [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.AfterSceneLoad)]
    static void Attach()
    {
        SceneManager.sceneLoaded -= SceneLoaded;
        SceneManager.sceneLoaded += SceneLoaded;
        SceneLoaded(SceneManager.GetActiveScene(), LoadSceneMode.Single);
    }

    static void SceneLoaded(Scene scene, LoadSceneMode mode)
    {
        if (scene.name != "GantryRobotArm" || FindObjectOfType<GantryTcpClient>() != null) return;
        Test_FKIK[] robots = FindObjectsOfType<Test_FKIK>();
        if (robots.Length != 1 || robots[0].gameObject.scene != scene) return;
        if (robots[0].GetComponent<SpindleController>() == null) return;
        robots[0].gameObject.AddComponent<GantryTcpClient>();
    }

    void Start()
    {
        robot = GetComponent<Test_FKIK>();
        spindle = GetComponent<SpindleController>();
        sceneName = gameObject.scene.name;
        string configured = Environment.GetEnvironmentVariable("UNIST_UNITY_TCP_PORT");
        if (!String.IsNullOrEmpty(configured) &&
            (!Int32.TryParse(configured, out port) || port < 1024 || port > 65535)) return;
        string folder = Environment.GetEnvironmentVariable("UNIST_SESSION_DIR");
        if (String.IsNullOrEmpty(folder))
            folder = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".unist-twin");
        sessionFile = Path.Combine(folder, "session-" + port + ".json");
        new Thread(ConnectLoop) { IsBackground = true, Name = "UNIST loopback JSON" }.Start();
    }

    // TCP는 메시지 단위가 아니므로 길이(4바이트, big endian)와 본문을 각각 끝까지 읽습니다.
    static byte[] ReadBytes(Stream stream, int count)
    {
        byte[] buffer = new byte[count];
        int offset = 0;
        while (offset < count)
        {
            int got = stream.Read(buffer, offset, count - offset);
            if (got == 0) throw new EndOfStreamException();
            offset += got;
        }
        return buffer;
    }

    static string ReadFrame(Stream stream)
    {
        int size = IPAddress.NetworkToHostOrder(BitConverter.ToInt32(ReadBytes(stream, 4), 0));
        if (size <= 0 || size > Limit) throw new InvalidDataException();
        return Utf8.GetString(ReadBytes(stream, size));
    }

    static void WriteFrame(Stream stream, string json)
    {
        byte[] body = Utf8.GetBytes(json);
        if (body.Length == 0 || body.Length > Limit) throw new InvalidDataException();
        byte[] header = BitConverter.GetBytes(IPAddress.HostToNetworkOrder(body.Length));
        stream.Write(header, 0, header.Length);
        stream.Write(body, 0, body.Length);
    }

    void ConnectLoop()
    {
        while (!closing)
        {
            if (disconnected || !File.Exists(sessionFile)) { Thread.Sleep(300); continue; }
            try
            {
                Session session = JsonUtility.FromJson<Session>(File.ReadAllText(sessionFile));
                if (session == null || String.IsNullOrEmpty(session.token)) throw new InvalidDataException();
                using (var client = new TcpClient(AddressFamily.InterNetwork))
                {
                    client.NoDelay = true;
                    client.ReceiveTimeout = client.SendTimeout = 5000;
                    lock (gate) { if (closing) return; socket = client; }
                    client.Connect(IPAddress.Loopback, port);
                    NetworkStream stream = client.GetStream();
                    WriteFrame(stream, JsonUtility.ToJson(new Hello { token = session.token, scene = sceneName }));
                    while (!closing)
                    {
                        string json = ReadFrame(stream);
                        lock (gate)
                        {
                            if (closing) return;
                            answered.Reset();
                            outgoing = null;
                            incoming = json;
                        }
                        if (!answered.WaitOne(3000) || closing) break;
                        string response;
                        lock (gate) response = outgoing;
                        if (response == null) break;
                        WriteFrame(stream, response);
                    }
                }
            }
            catch (Exception e) when (e is IOException || e is SocketException || e is ArgumentException ||
                                      e is UnauthorizedAccessException || e is ObjectDisposedException) { }
            finally
            {
                lock (gate) { incoming = outgoing = null; socket = null; disconnected = true; }
            }
            if (!closing) Thread.Sleep(500);
        }
    }

    static Vector3 Vector(float[] v)
    {
        if (v == null || v.Length != 3 || !Finite(v[0]) || !Finite(v[1]) || !Finite(v[2]))
            throw new ArgumentException("Expected a finite 3-vector");
        return new Vector3(v[0], v[1], v[2]);
    }

    static float[] Values(Vector3 v) => new[] { v.x, v.y, v.z };
    static bool Finite(float x) => !Single.IsNaN(x) && !Single.IsInfinity(x);

    void StopOwned()
    {
        if (!ownsMotion) return;
        if (robot != null) robot.StopQueuedMotion();
        if (spindle != null) spindle.CommandStopSpindle();
        ownsMotion = false;
    }

    Reply InvokeRobot(Call c)
    {
        if (c == null || c.id <= 0 || robot == null || spindle == null) throw new InvalidDataException();
        Reply result = new Reply { id = c.id, ok = true };
        switch (c.op)
        {
            case "state": break;
            case "evaluate":
                var e = robot.EvaluateRobotTarget(Vector(c.target), Vector(c.direction));
                result.reachable = e.valid && e.reachable && e.withinJointLimits;
                if (result.reachable) { result.margin = e.minJointMarginDeg; result.solution = e.motorAnglesDeg; }
                break;
            case "dry_run":
                if (c.samples < 1 || c.samples > 256) throw new ArgumentException("samples");
                var dry = robot.DryRunLinearDelta(Vector(c.delta), false, c.samples);
                result.ok = dry.ok;
                result.error = dry.reason;
                break;
            case "move":
                if (!Finite(c.feed) || c.feed <= 0 || robot.HasPendingMotion || robot.MotionPaused)
                    throw new ArgumentException("feed or queue");
                Vector3 target = Vector(c.target), direction = Vector(c.direction), gantry = Vector(c.gantry);
                ownsMotion = true;
                result.ok = robot.MoveCoordinatedTo(target, direction, gantry, c.feed);
                if (!result.ok) { result.error = "MoveCoordinatedTo truncated"; StopOwned(); }
                break;
            case "spindle":
                if (!Finite(c.rpm) || c.rpm < 0) throw new ArgumentException("rpm");
                ownsMotion = true;
                spindle.CommandStartSpindle(c.rpm);
                break;
            case "stop": StopOwned(); break;
            default: throw new InvalidDataException("Unknown operation");
        }
        result.tcp = Values(robot.currentMathTCP);
        result.gantry = Values(robot.CurrentGantryMm);
        result.motors = robot.CurrentMotorAnglesDeg();
        result.pending = robot.PendingMotionCount;
        result.truncated = robot.LastPathTruncated;
        result.paused = robot.MotionPaused;
        result.rpm = spindle.CommandedSignedRpm;
        result.fixed_dt = Time.fixedDeltaTime;
        return result;
    }

    void FixedUpdate()
    {
        if (disconnected) StopOwned();
    }

    void Update()
    {
        lock (gate)
        {
            if (disconnected) { StopOwned(); disconnected = false; }
            if (incoming == null || closing) return;
            Call call = null;
            try
            {
                call = JsonUtility.FromJson<Call>(incoming);
                outgoing = JsonUtility.ToJson(InvokeRobot(call));
            }
            catch (Exception e)
            {
                StopOwned();
                outgoing = JsonUtility.ToJson(new Reply { id = call == null ? 0 : call.id, ok = false, error = e.Message });
            }
            finally { incoming = null; answered.Set(); }
        }
    }

    void OnDisable()
    {
        closing = true;
        lock (gate) { incoming = null; socket?.Close(); answered.Set(); }
        StopOwned();
    }
}
