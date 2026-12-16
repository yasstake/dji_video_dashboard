BIN_DIR := $(HOME)/bin
REPO_DIR := $(CURDIR)

# command name -> scripts/*.py
BIN_SCRIPTS := render_overlay generate_start_map generate_landmark_panorama earth_studio_to_geotiff render_geotiff_track earth2geotiff

install:
	mkdir -p $(BIN_DIR)
	for f in $(BIN_SCRIPTS); do \
		sed -e 's#__REPO_DIR__#$(REPO_DIR)#g' -e "s#__SCRIPT__#scripts/$$f.py#g" \
			util/bin_wrapper.sh.tmpl > $(BIN_DIR)/$$f; \
		chmod +x $(BIN_DIR)/$$f; \
	done
	@echo "Installed to $(BIN_DIR): $(BIN_SCRIPTS)"
	@echo "Make sure $(BIN_DIR) is on your PATH."

uninstall:
	for f in $(BIN_SCRIPTS); do rm -f $(BIN_DIR)/$$f; done
