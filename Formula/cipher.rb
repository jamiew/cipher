class Cipher < Formula
  desc "Transcribe audio to MIDI and prepare WAV samples"
  homepage "https://github.com/jamiew/cipher"
  url "https://github.com/jamiew/cipher.git",
      tag:      "v0.2.0",
      revision: "3ebe124ad7ca3e89df6fe70b7a2bafcad55e0e93"

  depends_on "pkgconf" => :build
  depends_on "rust" => :build
  depends_on "uv" => :build
  depends_on "jpeg-turbo"
  depends_on "python@3.14"

  def install
    python = Formula["python@3.14"].opt_bin/"python3.14"
    libexec.install "pyproject.toml", "uv.lock", *Dir["*.py"].reject { |file| file.start_with?("test_") }
    ENV["UV_PROJECT_ENVIRONMENT"] = (libexec/"venv").to_s
    system "uv", "sync", "--project", libexec, "--python", python, "--no-python-downloads",
                 "--frozen", "--no-default-groups", "--link-mode", "copy"
    (bin/"cipher").write <<~SH
      #!/bin/sh
      export CIPHER_HOME="${CIPHER_HOME:-$HOME/.local/share/Cipher}"
      exec "#{libexec}/venv/bin/python" "#{libexec}/sample_cli.py" "$@"
    SH
  end

  test do
    ENV["CIPHER_HOME"] = testpath.to_s
    system libexec/"venv/bin/python", "-c", <<~PYTHON
      import pretty_midi as pm
      song = pm.PrettyMIDI()
      drums = pm.Instrument(0, is_drum=True)
      drums.notes.append(pm.Note(100, 36, 0, 0.25))
      song.instruments.append(drums)
      song.write('source.mid')
    PYTHON
    result = JSON.parse(shell_output("#{bin}/cipher midi source.mid --tracks drums --out parts"))
    assert_equal 1, result.dig("samples", 0, "tracks", 0, "notes")
    assert_path_exists testpath/"parts/mix.mid"
  end
end
