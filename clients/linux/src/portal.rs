//! xdg-desktop-portal rules for Wayland, pure so they are tested on any OS.
//! The D-Bus calls are in `portal_dbus` (Linux only).
//!
//! - ScreenCast: full screen is a monitor source; Private mode a window
//!   source, so the compositor streams that one window and nothing else.
//!   The user picks the source in the compositor's dialog.
//! - RemoteDesktop (drive mode): keyboard and pointer, in the same session
//!   as the screencast so absolute pointer positions map to the stream.
//! - GlobalShortcuts: the stop shortcut (see `monitor`).

use std::collections::BTreeMap;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, mpsc};
use std::time::Duration;

use freefall_client_core::privacy::{TargetBinding, WindowInfo};

pub const DESTINATION: &str = "org.freedesktop.portal.Desktop";
pub const OBJECT: &str = "/org/freedesktop/portal/desktop";

/// ScreenCast source types.
pub const SOURCE_MONITOR: u32 = 1;
pub const SOURCE_WINDOW: u32 = 2;
/// RemoteDesktop device types.
pub const DEVICE_KEYBOARD: u32 = 1;
pub const DEVICE_POINTER: u32 = 2;
/// ScreenCast cursor mode: drawn into the frames (so the model sees it).
pub const CURSOR_EMBEDDED: u32 = 2;
/// ScreenCast/RemoteDesktop persist_mode: keep permission until revoked.
pub const PERSIST_REVOKED: u32 = 2;
/// Persistent portal restore tokens file under `~/.freefall`.
pub const RESTORE_TOKENS_FILE: &str = "portal-restore-tokens.json";
/// How long a started stream may take to deliver its first frame.
pub const FIRST_FRAME_TIMEOUT: Duration = Duration::from_secs(5);

static TMP_SEQ: AtomicU64 = AtomicU64::new(0);

/// Key in `portal-restore-tokens.json` isolating monitor/window and
/// screen-only/RemoteDesktop permissions.
pub fn token_key(private: bool, remote: bool) -> &'static str {
    match (private, remote) {
        (false, false) => "screencast-monitor",
        (true, false) => "screencast-window",
        (false, true) => "remotedesktop-monitor",
        (true, true) => "remotedesktop-window",
    }
}

/// Persistent store for xdg-desktop-portal `restore_token`s under `~/.freefall`
/// (`0700` dir, `0600` atomic file write).
#[derive(Debug, Clone)]
pub struct RestoreTokenStore {
    path: Option<PathBuf>,
}

impl RestoreTokenStore {
    pub fn new(path: Option<PathBuf>) -> Self {
        Self { path }
    }

    pub fn default_store() -> Self {
        Self::new(default_tokens_path())
    }

    fn read_map(&self) -> BTreeMap<String, String> {
        let Some(path) = &self.path else {
            return BTreeMap::new();
        };
        let Ok(text) = std::fs::read_to_string(path) else {
            return BTreeMap::new();
        };
        serde_json::from_str::<BTreeMap<String, String>>(&text).unwrap_or_default()
    }

    fn write_map(&self, map: &BTreeMap<String, String>) -> Result<(), String> {
        let Some(path) = &self.path else {
            return Ok(());
        };
        if let Some(dir) = path.parent() {
            create_private_dir(dir).map_err(|e| format!("portal tokens dir {}: {e}", dir.display()))?;
        }
        let text = serde_json::to_string_pretty(map).map_err(|e| format!("portal tokens serialize: {e}"))?;
        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let tmp = path.with_extension(format!("tmp.{}.{seq}", std::process::id()));
        let write_res = (|| -> std::io::Result<()> {
            let mut opts = std::fs::OpenOptions::new();
            opts.write(true).create(true).truncate(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                opts.mode(0o600);
            }
            let mut file = opts.open(&tmp)?;
            file.write_all(text.as_bytes())?;
            file.flush()?;
            Ok(())
        })();
        if let Err(err) = write_res {
            let _ = std::fs::remove_file(&tmp);
            return Err(format!("portal tokens write {}: {err}", path.display()));
        }
        if let Err(err) = std::fs::rename(&tmp, path) {
            let _ = std::fs::remove_file(&tmp);
            return Err(format!("portal tokens rename {}: {err}", path.display()));
        }
        Ok(())
    }

    pub fn load(&self, key: &str) -> Option<String> {
        self.read_map()
            .get(key)
            .map(|v| v.trim())
            .filter(|v| !v.is_empty())
            .map(str::to_string)
    }

    pub fn save(&self, key: &str, token: &str) -> Result<(), String> {
        let trimmed = token.trim();
        if trimmed.is_empty() || self.path.is_none() {
            return Ok(());
        }
        let mut map = self.read_map();
        map.insert(key.to_string(), trimmed.to_string());
        self.write_map(&map)
    }

    pub fn remove(&self, key: &str) -> Result<(), String> {
        let Some(path) = &self.path else {
            return Ok(());
        };
        if !path.exists() {
            return Ok(());
        }
        let mut map = self.read_map();
        if map.remove(key).is_none() {
            return Ok(());
        }
        self.write_map(&map)
    }
}

fn default_tokens_path() -> Option<PathBuf> {
    let order = if cfg!(windows) {
        ["USERPROFILE", "HOME"]
    } else {
        ["HOME", "USERPROFILE"]
    };
    let home = order
        .iter()
        .find_map(|name| std::env::var_os(name).filter(|h| !h.is_empty()))?;
    Some(Path::new(&home).join(".freefall").join(RESTORE_TOKENS_FILE))
}

fn create_private_dir(dir: &Path) -> std::io::Result<()> {
    if dir.is_dir() {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(dir)?.permissions().mode();
            if mode & 0o077 != 0 {
                std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700))?;
            }
        }
        return Ok(());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new().recursive(true).mode(0o700).create(dir)
    }
    #[cfg(not(unix))]
    {
        std::fs::create_dir_all(dir)
    }
}

pub fn source_type(private: bool) -> u32 {
    if private { SOURCE_WINDOW } else { SOURCE_MONITOR }
}

/// The Request object a portal call will answer on: the sender's unique
/// name without ':' and with '.' as '_', then the handle token.
pub fn request_path(unique_name: &str, token: &str) -> String {
    let sender = unique_name.trim_start_matches(':').replace('.', "_");
    format!("{OBJECT}/request/{sender}/{token}")
}

/// Request.Response codes.
pub fn response(code: u32) -> Result<(), String> {
    match code {
        0 => Ok(()),
        1 => Err("the user cancelled the portal dialog".into()),
        _ => Err("the portal request failed".into()),
    }
}

/// One PipeWire stream the portal started.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct Stream {
    pub node: u32,
    /// Position in the compositor's logical space (monitor sources).
    pub position: Option<[i32; 2]>,
    pub size: Option<[i32; 2]>,
    pub source_type: Option<u32>,
    /// `pipewire-serial` (ScreenCast v6). Unlike `node`, which can name
    /// another node in the client's own PipeWire connection, a serial is
    /// never reused. Older portals send none.
    pub serial: Option<u64>,
}

impl Stream {
    /// `[x, y, w, h]` in logical points, from the stream properties (or the
    /// frame size when the compositor omits the size or reports an empty one).
    pub fn bounds(&self, frame: Option<[u32; 2]>) -> Option<[f64; 4]> {
        let [x, y] = self.position.unwrap_or([0, 0]);
        let [w, h] = match self.size {
            Some([w, h]) if w > 0 && h > 0 => [f64::from(w), f64::from(h)],
            _ => frame?.map(f64::from),
        };
        (w > 0.0 && h > 0.0).then_some([x as f64, y as f64, w, h])
    }
}

/// The window list a Wayland session can offer: in Private mode the one
/// window the user picked for the target, filling the stream. Wayland does
/// not say which process owns that window; the binding is the user's pick.
pub fn private_window(stream: &Stream, target: TargetBinding, frame: Option<[u32; 2]>) -> Vec<WindowInfo> {
    match (stream.source_type, stream.bounds(frame)) {
        (Some(SOURCE_WINDOW), Some(b)) => vec![WindowInfo {
            owner: target,
            rect: [0.0, 0.0, b[2], b[3]],
            on_screen: true,
        }],
        _ => Vec::new(),
    }
}

/// A node the portal's PipeWire remote lists: its global id and the
/// `object.serial` it carries, if any.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RemoteNode {
    pub id: u32,
    pub serial: Option<u64>,
}

/// What the capture stream links to (`target.object`).
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Link {
    /// A node serial: the portal's own (ScreenCast v6), or the one the
    /// remote lists for the node id that same portal session returned.
    Serial(u64),
    /// The portal session's node id, listed by the remote without a serial.
    Node(u32),
}

/// Picks the one node the capture may link to, from the portal session's
/// stream and the nodes its PipeWire remote lists. Never guesses: the
/// stream's serial, else its node id, must be listed, or this refuses
/// (public #1185, #1222).
pub fn link_target(stream: &Stream, remote: &[RemoteNode]) -> Result<Link, String> {
    if let Some(serial) = stream.serial {
        return match remote.iter().any(|n| n.serial == Some(serial)) {
            true => Ok(Link::Serial(serial)),
            false => Err(format!(
                "pipewire: the portal's stream (serial {serial}) is not in its PipeWire remote; \
                 refusing to capture, so no other camera or screen is linked"
            )),
        };
    }
    match remote.iter().find(|n| n.id == stream.node) {
        Some(RemoteNode { serial: Some(s), .. }) => Ok(Link::Serial(*s)),
        Some(n) => Ok(Link::Node(n.id)),
        None => Err(format!(
            "pipewire: the portal gave no stream serial (ScreenCast older than v6) and its node {} \
             is not in its PipeWire remote; refusing to capture, so no other camera or screen is linked",
            stream.node
        )),
    }
}

/// Stores the newest frame; the first one also says the stream is ready.
/// The portal starts the stream before the compositor has drawn into it,
/// and until then there is nothing to send and (KDE window streams) no
/// size, so readiness waits for a frame (public #801, #398).
pub fn publish_frame<T>(latest: &Mutex<Option<T>>, frame: T, ready: &mpsc::Sender<Result<(), String>>) {
    let Ok(mut slot) = latest.lock() else { return };
    if slot.replace(frame).is_none() {
        let _ = ready.send(Ok(()));
    }
}

/// The error for a capture stream PipeWire put in its error state, sent at
/// once so the client stops instead of waiting out `FIRST_FRAME_TIMEOUT`.
/// "no more input formats" means the compositor and the client found no
/// video format in common (public #1495: niri requires a DMA-BUF modifier,
/// and Freefall can only read linear ones).
pub fn stream_failed(error: &str) -> String {
    if error.contains("no more input formats") {
        format!(
            "pipewire: the compositor offers no video format Freefall can read ({error}): it shares \
             only shared-memory or linear DMA-BUF frames in 32-bit RGB, and this compositor or GPU \
             offered neither; capture stopped"
        )
    } else {
        format!("pipewire: the capture stream failed ({error}); capture stopped")
    }
}

/// Waits for `publish_frame`'s first signal, a setup error from the
/// PipeWire thread, or `timeout`.
pub fn wait_for_first_frame(ready: &mpsc::Receiver<Result<(), String>>, timeout: Duration) -> Result<(), String> {
    match ready.recv_timeout(timeout) {
        Ok(result) => result,
        Err(mpsc::RecvTimeoutError::Timeout) => Err(format!(
            "pipewire: timed out waiting for the first frame: no frame from the compositor in {} s",
            timeout.as_secs()
        )),
        Err(mpsc::RecvTimeoutError::Disconnected) => Err("pipewire thread ended".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn node(id: u32, serial: Option<u64>) -> RemoteNode {
        RemoteNode { id, serial }
    }

    #[test]
    fn a_portal_serial_is_linked_by_serial_even_when_its_node_id_names_another_node() {
        // The portal said node 42, serial 900; in this connection id 42 is
        // a camera (serial 7). The link goes to serial 900 only.
        let stream = Stream {
            node: 42,
            serial: Some(900),
            ..Stream::default()
        };
        let remote = [node(42, Some(7)), node(57, Some(900))];
        assert_eq!(link_target(&stream, &remote), Ok(Link::Serial(900)));
    }

    #[test]
    fn a_portal_serial_the_remote_does_not_list_is_refused() {
        let stream = Stream {
            node: 42,
            serial: Some(900),
            ..Stream::default()
        };
        // Same id, other serial: still refused, never matched by id.
        let err = link_target(&stream, &[node(42, Some(7))]).unwrap_err();
        assert!(err.contains("serial 900") && err.contains("refusing"), "{err}");
        assert!(link_target(&stream, &[]).is_err());
    }

    #[test]
    fn without_a_serial_only_the_sessions_own_node_id_is_linked() {
        let stream = Stream {
            node: 42,
            ..Stream::default()
        };
        // The remote's serial for that id pins the link to that node.
        assert_eq!(
            link_target(&stream, &[node(7, Some(1)), node(42, Some(900))]),
            Ok(Link::Serial(900))
        );
        // A remote with no serials: the id itself.
        assert_eq!(
            link_target(&stream, &[node(7, None), node(42, None)]),
            Ok(Link::Node(42))
        );
    }

    #[test]
    fn without_a_serial_an_unlisted_node_id_is_refused() {
        let stream = Stream {
            node: 42,
            ..Stream::default()
        };
        // Another node is listed (a camera, say); it is never picked.
        for remote in [vec![node(7, Some(1))], vec![node(43, None)], Vec::new()] {
            let err = link_target(&stream, &remote).unwrap_err();
            assert!(
                err.contains("no stream serial") && err.contains("node 42") && err.contains("refusing"),
                "{err}"
            );
        }
    }

    #[test]
    fn only_use_frame_dimensions_when_portal_size_is_unavailable() {
        let mut stream = Stream {
            position: Some([-800, 10]),
            ..Stream::default()
        };
        let frame = Some([1600, 1200]);
        for size in [None, Some([0, 0]), Some([800, 0]), Some([-1, 600])] {
            stream.size = size;
            assert_eq!(stream.bounds(None), None);
            assert_eq!(stream.bounds(Some([0, 600])), None);
            assert_eq!(stream.bounds(frame), Some([-800.0, 10.0, 1600.0, 1200.0]));
        }

        // Keep logical dimensions on a scaled display.
        stream.size = Some([800, 600]);
        assert_eq!(stream.bounds(frame), Some([-800.0, 10.0, 800.0, 600.0]));
    }

    #[test]
    fn first_frame_supplies_missing_portal_bounds_before_ready() {
        let stream = Stream::default();
        let latest: Mutex<Option<[u32; 2]>> = Mutex::new(None);
        let (tx, rx) = mpsc::channel();
        let bounds = || stream.bounds(*latest.lock().unwrap());
        assert_eq!(bounds(), None);
        assert!(
            wait_for_first_frame(&rx, Duration::ZERO)
                .unwrap_err()
                .contains("timed out")
        );

        publish_frame(&latest, [2, 1], &tx);
        wait_for_first_frame(&rx, Duration::ZERO).unwrap();
        assert_eq!(bounds(), Some([0.0, 0.0, 2.0, 1.0]));

        // Later frames replace the newest one and never signal again.
        publish_frame(&latest, [3, 1], &tx);
        assert_eq!(bounds(), Some([0.0, 0.0, 3.0, 1.0]));
        assert_eq!(rx.try_recv(), Err(mpsc::TryRecvError::Empty));
    }

    #[test]
    fn startup_preserves_setup_errors_and_detects_worker_exit() {
        let (tx, rx) = mpsc::channel();
        tx.send(Err("pipewire: setup failed".into())).unwrap();
        drop(tx);
        assert_eq!(
            wait_for_first_frame(&rx, Duration::ZERO).unwrap_err(),
            "pipewire: setup failed"
        );
        assert_eq!(
            wait_for_first_frame(&rx, Duration::ZERO).unwrap_err(),
            "pipewire thread ended"
        );
    }

    #[test]
    fn a_failed_format_negotiation_stops_at_once_with_a_clear_error() {
        // public #1495: the link fails with "no more input formats"; the
        // stream's error state is sent on the ready channel and ends the
        // wait right away, not after FIRST_FRAME_TIMEOUT.
        let (tx, rx) = mpsc::channel();
        let worker = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(20));
            let _ = tx.send(Err(stream_failed("no more input formats")));
        });
        let start = std::time::Instant::now();
        let err = wait_for_first_frame(&rx, FIRST_FRAME_TIMEOUT).unwrap_err();
        worker.join().unwrap();
        assert!(start.elapsed() < Duration::from_secs(2), "{:?}", start.elapsed());
        assert!(!err.contains("timed out"), "{err}");
        assert!(err.contains("no video format Freefall can read"), "{err}");
        assert!(err.contains("no more input formats"), "{err}");
        assert!(err.contains("capture stopped"), "{err}");
    }

    #[test]
    fn other_stream_errors_keep_pipewires_message() {
        let err = stream_failed("error alloc buffers: Invalid argument");
        assert_eq!(
            err,
            "pipewire: the capture stream failed (error alloc buffers: Invalid argument); capture stopped"
        );
    }

    #[test]
    fn first_frame_wait_times_out_with_a_clear_error() {
        let (_tx, rx) = mpsc::channel::<Result<(), String>>();
        let start = std::time::Instant::now();
        let err = wait_for_first_frame(&rx, Duration::from_millis(50)).unwrap_err();
        assert!(start.elapsed() >= Duration::from_millis(50));
        assert!(err.contains("no frame from the compositor"), "{err}");
    }

    /// KDE Plasma on Wayland: a window stream's portal properties carry no
    /// size (or 0 x 0). Private mode has no window until the first frame,
    /// and then the window fills the frame. A frame that arrives on the
    /// PipeWire thread reaches the capture side through the shared slot.
    #[test]
    fn kde_window_stream_without_a_size_gets_its_window_from_the_first_frame() {
        let t = TargetBinding { pid: 7, start_time: 8 };
        for size in [None, Some([0, 0])] {
            let kde = Stream {
                node: 52,
                position: None,
                size,
                source_type: Some(SOURCE_WINDOW),
                serial: None,
            };
            let latest = std::sync::Arc::new(Mutex::new(None::<[u32; 2]>));
            let (tx, rx) = mpsc::channel();
            assert!(private_window(&kde, t, *latest.lock().unwrap()).is_empty());

            let shared = latest.clone();
            let worker = std::thread::spawn(move || {
                std::thread::sleep(Duration::from_millis(20));
                publish_frame(&shared, [750, 444], &tx);
            });
            wait_for_first_frame(&rx, FIRST_FRAME_TIMEOUT).unwrap();
            worker.join().unwrap();
            assert_eq!(
                private_window(&kde, t, *latest.lock().unwrap()),
                vec![WindowInfo {
                    owner: t,
                    rect: [0.0, 0.0, 750.0, 444.0],
                    on_screen: true
                }]
            );
        }
    }

    #[test]
    fn paths_codes_and_streams() {
        assert_eq!(
            request_path(":1.42", "ff_1"),
            "/org/freedesktop/portal/desktop/request/1_42/ff_1"
        );
        assert!(response(0).is_ok());
        assert!(response(1).unwrap_err().contains("cancelled"));
        assert!(response(2).is_err());
        assert_eq!(source_type(true), SOURCE_WINDOW);
        let monitor = Stream {
            node: 40,
            position: Some([1920, 0]),
            size: Some([2560, 1440]),
            source_type: Some(SOURCE_MONITOR),
            serial: None,
        };
        assert_eq!(monitor.bounds(None), Some([1920.0, 0.0, 2560.0, 1440.0]));
        let t = TargetBinding { pid: 5, start_time: 6 };
        assert!(
            private_window(&monitor, t, None).is_empty(),
            "a monitor stream is never a Private-mode window"
        );
        let window = Stream {
            node: 41,
            position: None,
            size: None,
            source_type: Some(SOURCE_WINDOW),
            serial: None,
        };
        assert_eq!(window.bounds(None), None);
        let empty = Stream {
            size: Some([0, 0]),
            ..window.clone()
        };
        assert_eq!(empty.bounds(None), None, "a 0 x 0 size is no size");
        assert_eq!(empty.bounds(Some([800, 600])), Some([0.0, 0.0, 800.0, 600.0]));
        let w = private_window(&window, t, Some([800, 600]));
        assert_eq!(
            w,
            vec![WindowInfo {
                owner: t,
                rect: [0.0, 0.0, 800.0, 600.0],
                on_screen: true
            }]
        );
    }

    #[test]
    fn restore_token_store_keys_persistence_and_permissions() {
        assert_eq!(token_key(false, false), "screencast-monitor");
        assert_eq!(token_key(true, false), "screencast-window");
        assert_eq!(token_key(false, true), "remotedesktop-monitor");
        assert_eq!(token_key(true, true), "remotedesktop-window");

        let dir = std::env::temp_dir().join(format!("freefall-portal-tokens-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let path = dir.join(".freefall").join(RESTORE_TOKENS_FILE);
        let store = RestoreTokenStore::new(Some(path.clone()));

        assert_eq!(store.load("screencast-monitor"), None);
        store.save("screencast-monitor", "   ").unwrap();
        assert!(!path.exists(), "empty tokens are ignored");

        store.save("screencast-monitor", "tok-1").unwrap();
        store.save("remotedesktop-window", "tok-2").unwrap();
        assert_eq!(store.load("screencast-monitor").as_deref(), Some("tok-1"));
        assert_eq!(store.load("remotedesktop-window").as_deref(), Some("tok-2"));

        // Overwrite keeps other keys intact.
        store.save("screencast-monitor", "tok-1b").unwrap();
        assert_eq!(store.load("screencast-monitor").as_deref(), Some("tok-1b"));
        assert_eq!(store.load("remotedesktop-window").as_deref(), Some("tok-2"));

        // Remove only the named key.
        store.remove("screencast-monitor").unwrap();
        assert_eq!(store.load("screencast-monitor"), None);
        assert_eq!(store.load("remotedesktop-window").as_deref(), Some("tok-2"));

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let dir_mode = std::fs::metadata(path.parent().unwrap()).unwrap().permissions().mode();
            let file_mode = std::fs::metadata(&path).unwrap().permissions().mode();
            assert_eq!(dir_mode & 0o077, 0);
            assert_eq!(file_mode & 0o077, 0);
        }

        // Corrupt file degrades gracefully and can be overwritten.
        std::fs::write(&path, b"{not json").unwrap();
        assert_eq!(store.load("remotedesktop-window"), None);
        store.save("screencast-window", "tok-3").unwrap();
        assert_eq!(store.load("screencast-window").as_deref(), Some("tok-3"));

        // An existing too-permissive directory is tightened to 0700 on save.
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let parent = path.parent().unwrap();
            std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o755)).unwrap();
            store.save("screencast-window", "tok-4").unwrap();
            let dir_mode = std::fs::metadata(parent).unwrap().permissions().mode();
            assert_eq!(dir_mode & 0o077, 0);
        }

        let _ = std::fs::remove_dir_all(&dir);
    }
}
