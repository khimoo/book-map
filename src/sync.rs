use crate::{
    export::Source,
    ink::{Ink, Stroke},
    map::Map,
    pdf::Renderer,
    store::Store,
};
use gtk::{gio, glib, prelude::*};
use std::{
    cell::RefCell,
    collections::HashSet,
    fs,
    path::{Path, PathBuf},
    process::Command,
    rc::Rc,
};

#[derive(serde::Deserialize)]
struct State {
    view: String,
    original: String,
    name: String,
    suppressed: HashSet<String>,
}

pub fn load(
    dir: &Path,
    original: &Source,
    ink: &mut Ink,
) -> Result<Option<(Source, Renderer, String)>, String> {
    let file = dir.join("state.json");
    if !file.try_exists().map_err(|e| e.to_string())? {
        return Ok(None);
    }
    let state: State = serde_json::from_slice(&fs::read(file).map_err(|e| e.to_string())?)
        .map_err(|e| e.to_string())?;
    let hash = glib::compute_checksum_for_data(
        glib::ChecksumType::Sha256,
        &fs::read(&original.path).map_err(|e| e.to_string())?,
    )
    .unwrap();
    if state.original != hash.as_str() {
        return Err("元のPDFが変更されています。同期したPDFは別に保存されています。".into());
    }
    let path = dir.join(state.view);
    let mut source = Source::new(&path).map_err(|e| e.to_string())?;
    source.original = original.path.clone();
    let renderer = Renderer::open(&path)?;
    ink.suppressed = state.suppressed;
    Ok(Some((source, renderer, state.name)))
}

fn transfer(dir: PathBuf, source: Source, strokes: Vec<Stroke>) -> Result<(), String> {
    let python = std::env::var_os("BOOK_MAP_PYTHON").ok_or("nix develop から起動してください。")?;
    let temp = tempfile::tempdir().map_err(|e| e.to_string())?;
    let ids: Vec<_> = strokes
        .iter()
        .filter_map(|s| s.pdf.as_ref().map(|p| &p.id))
        .collect();
    fs::write(
        temp.path().join("ids.json"),
        serde_json::to_vec(&ids).unwrap(),
    )
    .map_err(|e| e.to_string())?;
    source.save(&temp.path().join("pc.pdf"), &strokes, true)?;
    let output = Command::new(python)
        .arg("-P")
        .arg("-c")
        .arg(include_str!("sync.py"))
        .arg(dir)
        .arg(source.path)
        .arg(temp.path())
        .output()
        .map_err(|e| e.to_string())?;
    if !output.status.success() {
        return Err(fs::read_to_string(temp.path().join("error")).unwrap_or_else(|_|"端末との通信またはPDFの処理に失敗しました。端末の接続とペアリングを確認してください。".into()));
    }
    Ok(())
}

pub struct Session {
    pub store: Rc<RefCell<Store>>,
    pub ink: Rc<RefCell<Ink>>,
    pub model: Rc<RefCell<Map>>,
    pub original: Source,
    pub current: Rc<RefCell<Source>>,
}

impl Session {
    async fn run(&self) -> Result<String, String> {
        let dir = self.store.borrow().sync_dir.clone();
        let strokes = {
            let mut ink = self.ink.borrow_mut();
            ink.end_stroke();
            self.store
                .borrow_mut()
                .save(&mut ink)
                .map_err(|e| e.to_string())?;
            ink.strokes
                .iter()
                .filter(|s| s.pdf.is_some())
                .cloned()
                .collect()
        };
        let original = self.original.clone();
        let root = dir.clone();
        gio::spawn_blocking(move || transfer(root, original, strokes))
            .await
            .map_err(|_| "同期を中断しました。")??;
        let mut ink = self.ink.borrow_mut();
        let (source, renderer, name) =
            load(&dir, &self.original, &mut ink)?.ok_or("同期結果がありません。")?;
        self.current.replace(source);
        let mut map = Map::new(renderer);
        map.view = self.model.borrow().view;
        map.set_hidden(&ink.hidden);
        self.model.replace(map);
        Ok(format!("PC-Exchange / {name}"))
    }

    pub fn attach(self, button: &gtk::Button, window: &gtk::ApplicationWindow) {
        let session = Rc::new(self);
        button.connect_clicked(glib::clone!(#[weak] window, move |_|{
            let session = session.clone();
            glib::spawn_future_local(async move {
                let first = !session.store.borrow().sync_dir.join("state.json").exists();
                let answer = gtk::AlertDialog::builder()
                    .message("QUADERNOと同期しますか？")
                    .detail(if first {
                        "PC-Exchange に注釈入りのPDFを作ります。ノートの線と非表示の設定はPCに残ります。"
                    } else {
                        "端末でこの文書を閉じてください。PDFペンの追記と取り消し、端末での編集を反映します。"
                    })
                    .buttons(["キャンセル","同期"]).cancel_button(0).build().choose_future(Some(&window)).await;
                if !matches!(answer, Ok(1)) { return; }
                window.set_sensitive(false);
                window.set_cursor_from_name(Some("wait"));
                let result = session.run().await;
                window.set_cursor_from_name(None);
                window.set_sensitive(true);
                window.queue_draw();
                let (message, detail) = match result {
                    Ok(name) => ("同期しました", name),
                    Err(reason) => ("同期できませんでした", reason),
                };
                gtk::AlertDialog::builder().message(message).detail(detail).buttons(["閉じる"]).build().show(Some(&window));
            });
        }));
    }
}
