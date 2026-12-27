// Editor-only spectator camera for a disposable copy of the GantryRobotArm scene.
// No application code or object in the source project is changed. One-way video output.
using System;
using System.IO;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;

[InitializeOnLoad]
public static class GantryShowCamera
{
    [Serializable] sealed class Header { public string key; public int size; public float[] pose; }
    const string Active = "Twinverse.Show.Play";
    const int W = 1120, H = 630;
    static readonly string key = Environment.GetEnvironmentVariable("TWINVERSE_CAMERA_KEY");
    static readonly string stopFile = Environment.GetEnvironmentVariable("TWINVERSE_CAMERA_STOP");
    static double last, retryAt;
    static int lastTick;
    static Test_FKIK robot;
    static SpindleController spindle;
    static Camera camera;
    static Transform tool;
    static Vector3 home;
    static RenderTexture target;
    static Texture2D atlas;
    static TcpClient socket;
    static int busy;
    static volatile bool stopping;

    static GantryShowCamera() { EditorApplication.update += Tick; }
    public static void Begin()
    {
        if (string.IsNullOrEmpty(key) || string.IsNullOrEmpty(stopFile))
            throw new InvalidOperationException("Run with demo.cmd show");
        EditorSceneManager.OpenScene("Assets/GantryRobotArm/Scenes/GantryRobotArm.unity", OpenSceneMode.Single);
        SessionState.SetBool(Active, true);
        EditorApplication.isPlaying = true;
    }

    static void Setup()
    {
        robot = UnityEngine.Object.FindObjectOfType<Test_FKIK>();
        Camera src = Camera.main;
        if (!src || !robot || !robot.fkikTest || !robot.fkikTest.TCP || robot.currentMathTCP.magnitude < 1) return;
        if (!UnityEngine.Object.FindObjectOfType<GantryTcpClient>()) return;
        spindle = robot.GetComponent<SpindleController>();
        tool = robot.fkikTest.TCP.transform;
        home = tool.position;
        Application.runInBackground = true;
        Application.targetFrameRate = 75;
        var go = new GameObject("Twinverse spectator") { hideFlags=HideFlags.HideAndDontSave };
        camera = go.AddComponent<Camera>();
        camera.CopyFrom(src);
        camera.enabled = false;
        camera.cullingMask &= ~(1 << 5);
        camera.nearClipPlane=.002f;
        camera.farClipPlane=80f;
        camera.allowHDR=false;
        camera.allowMSAA=true;
        camera.useOcclusionCulling=false;
        camera.clearFlags=CameraClearFlags.SolidColor;
        camera.backgroundColor=new Color32(223,233,242,255);
        target=new RenderTexture(W,H,24,RenderTextureFormat.ARGB32) { antiAliasing=4 };
        target.Create();
        camera.targetTexture=target;
        camera.aspect=(float)W/H;
        atlas=new Texture2D(W*2,H,TextureFormat.RGB24,false);
        Debug.Log("TWINVERSE CAMERA " + SystemInfo.graphicsDeviceName);
    }

    static void Shot(Vector3 focus, float yaw, float pitch, float distance, float fov, int offset)
    {
        camera.fieldOfView=fov;
        var rotation=Quaternion.Euler(pitch,yaw,0);
        camera.transform.SetPositionAndRotation(focus-rotation*Vector3.forward*distance,rotation);
        camera.Render();
        RenderTexture.active=target;
        atlas.ReadPixels(new Rect(0,0,W,H),offset,0,false);
    }

    static void Capture(double now)
    {
        var previous = RenderTexture.active;
        try
        {
            // Frames are captured in one Editor update, before the next physics step.
            Shot(new Vector3(-.10f,.64f,.08f),215+6*Mathf.Sin((float)now*.14f),20,3.46f,39,0);
            Shot(home+new Vector3(0,.010f,0),265,32,.210f,24,W);
        }
        finally { RenderTexture.active=previous; }
        var uv=camera.WorldToViewportPoint(tool.position);
        var p=robot.currentMathTCP;
        byte[] jpg=atlas.EncodeToJPG(89);
        var m=new Header{key=key,size=jpg.Length,pose=new float[]{uv.x,1-uv.y,p.x,p.y,p.z,
                         spindle.CommandedSignedRpm,robot.PendingMotionCount}};
        var text=Encoding.UTF8.GetBytes(JsonUtility.ToJson(m));
        var prefix=BitConverter.GetBytes(System.Net.IPAddress.HostToNetworkOrder(text.Length));
        // Never block the Editor's physics loop on a slow spectator. Keep at most
        // one frame in flight. Only byte buffers leave the Unity main thread.
        Interlocked.Exchange(ref busy,1);
        ThreadPool.QueueUserWorkItem(_=>{
            try {
                if(stopping) return;
                if(socket==null) {
                    socket=new TcpClient { NoDelay=true, SendTimeout=1500 };
                    socket.Connect("127.0.0.1",9114);
                }
                var ns=socket.GetStream();
                ns.Write(prefix,0,prefix.Length);
                ns.Write(text,0,text.Length);
                ns.Write(jpg,0,jpg.Length);
            } catch (Exception) {
                socket?.Close(); socket=null;
                if(!stopping) Thread.Sleep(400);
            } finally {
                if(stopping) socket?.Close();
                Interlocked.Exchange(ref busy,0);
            }
        });
    }

    static void Tick()
    {
        if (!SessionState.GetBool(Active,false)) return;
        if (File.Exists(stopFile)) {
            stopping=true; socket?.Close();
            if (EditorApplication.isPlayingOrWillChangePlaymode) {EditorApplication.isPlaying=false;return;}
            SessionState.SetBool(Active,false);
            EditorApplication.Exit(0);
            return;
        }
        double now=EditorApplication.timeSinceStartup;
        if (!EditorApplication.isPlaying || Time.frameCount<16 || Time.frameCount==lastTick || now<retryAt) return;
        lastTick=Time.frameCount;
        if (!camera) {Setup();return;}
        if(now-last<1.0/27.0 || Volatile.Read(ref busy)!=0) return;
        last=now;
        try
        {
            Capture(now);
        }
        catch (Exception e)
        {
            socket?.Close(); socket=null;
            retryAt=now+1.5;
            Debug.LogWarning("Camera channel retry " + e.GetType().Name);
        }
    }
}
