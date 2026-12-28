{
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/1fbe61b5b2777efca71359c92e61e1a638760997";
  outputs = { nixpkgs, ... }:
    let pkgs = nixpkgs.legacyPackages.x86_64-linux;
        device = pkgs.callPackage ./quaderno.nix {};
        syncPython = pkgs.python3.withPackages (p: [ device p.pymupdf ]);
    in {
      devShells.x86_64-linux.default = pkgs.mkShell {
        shellHook = ''
          export BOOK_MAP_PYTHON="${syncPython}/bin/python3"
          export XDG_DATA_DIRS="${pkgs.gtk4}/share/gsettings-schemas/${pkgs.gtk4.name}:${pkgs.gsettings-desktop-schemas}/share/gsettings-schemas/${pkgs.gsettings-desktop-schemas.name}:$XDG_DATA_DIRS"
        '';
        packages = with pkgs; [ cargo rustc rustfmt pkg-config gtk4 mupdf ];
      };
    };
}
