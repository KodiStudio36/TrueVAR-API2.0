/*
 * TournamentDocs — adds generated PDFs to the tournament's documents
 * (POST /api/tournaments/{id}/documents, stored in Firebase Storage and
 * listed on the public tournament page for logged-in users).
 *
 *   TournamentDocs.offer({
 *       tournamentId, source: "poomsae_draw" | "brackets" | "results",
 *       label: "poomsae draw",            // used in the confirm text
 *       build: async () => { …doc.save(name)… },   // any existing PDF builder
 *       notify: (text, isError) => …,     // optional, defaults to alert()
 *   })
 *
 * Asks with confirm() first. While `build` runs, jsPDF's save() is swapped
 * for one that collects the PDF instead of downloading it (jsPDF copies
 * jsPDF.API onto every new document, over its built-in save), so the
 * existing download functions are reused as they are. Each source keeps
 * one current version: a new upload replaces the previous one.
 */
(function (global) {
    "use strict";

    async function capturePdfs(build) {
        const jsPDF = global.jspdf && global.jspdf.jsPDF;
        if (!jsPDF) throw new Error("PDF library failed to load — check your connection and retry.");
        const files = [];
        const had = Object.prototype.hasOwnProperty.call(jsPDF.API, "save");
        const previous = jsPDF.API.save;
        jsPDF.API.save = function (filename) {
            files.push({ name: filename || "document.pdf", blob: this.output("blob") });
            return this;
        };
        try {
            await build();
        } finally {
            if (had) jsPDF.API.save = previous;
            else delete jsPDF.API.save;
        }
        return files;
    }

    async function upload(tournamentId, { blob, fileName, name, source, part }) {
        const form = new FormData();
        form.append("file", blob, fileName);
        if (name) form.append("name", name);
        form.append("source", source || "upload");
        if (part) form.append("part", String(part));
        const res = await fetch(`/api/tournaments/${encodeURIComponent(tournamentId)}/documents`, {
            method: "POST", body: form,
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `Upload failed (${res.status})`);
        return data;
    }

    // "open_2026_results_round_robin.pdf" with base "open_2026_results" → "round robin"
    function partSuffix(fileName, files) {
        if (files.length < 2) return "";
        const names = files.map(f => f.name.replace(/\.pdf$/i, ""));
        let common = names[0];
        names.forEach(n => { while (!n.startsWith(common)) common = common.slice(0, -1); });
        return fileName.replace(/\.pdf$/i, "").slice(common.length).replace(/[_-]+/g, " ").trim();
    }

    async function offer({ tournamentId, source, label, build, notify }) {
        const say = notify || ((text, isError) => alert(text));
        const Label = label.charAt(0).toUpperCase() + label.slice(1);
        if (!confirm(
            `Add the ${label} PDF to this tournament's documents?\n\n` +
            `Logged-in users can download it from the public tournament page. ` +
            `It replaces the ${label} added there before.`
        )) return false;
        try {
            const files = await capturePdfs(build);
            if (!files.length) throw new Error(`No ${label} PDF was built — nothing added.`);
            for (let i = 0; i < files.length; i++) {
                const suffix = partSuffix(files[i].name, files);
                await upload(tournamentId, {
                    blob: files[i].blob, fileName: files[i].name, source, part: i + 1,
                    name: suffix ? `${Label} — ${suffix}` : Label,
                });
            }
            say(`${Label} added to the tournament documents.`);
            return true;
        } catch (err) {
            console.error("Adding to documents failed", err);
            alert(`Couldn't add the ${label} to the documents: ${err.message || err}`);
            return false;
        }
    }

    global.TournamentDocs = { offer, upload, capturePdfs };
})(window);
