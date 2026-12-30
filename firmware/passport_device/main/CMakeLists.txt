set(LIVE "${CMAKE_CURRENT_LIST_DIR}/../../passport_connectivity/main")
set(SUITE "${CMAKE_CURRENT_LIST_DIR}/../../passport_suite/main")
idf_component_register(SRCS "board.cpp" "codec_memory.cpp" "${LIVE}/main.cpp" "${LIVE}/live_services.cpp" "${LIVE}/audio_pipe.cpp" "${LIVE}/ble_dictation.cpp" "${LIVE}/ppp_link.cpp" "${SUITE}/suite.cpp" "${SUITE}/domain.cpp" "${SUITE}/settings.cpp" "${SUITE}/ui.cpp" "${SUITE}/ui_font.cpp" "${SUITE}/status_font.cpp" "${SUITE}/lunar.cpp"
 INCLUDE_DIRS "." "${LIVE}" "${SUITE}"
 PRIV_REQUIRES esp_partition esp_app_format tcp_transport esp-tls
 REQUIRES suite_lvgl esp_wifi esp_event esp_netif nvs_flash mbedtls esp_timer esp_http_server esp_http_client bt espressif__cjson espressif__esp_audio_codec espressif__esp_codec_dev espressif__esp-dsp espressif__esp-sr esp_partition esp_driver_usb_serial_jtag esp_driver_uart esp_driver_i2s esp_driver_i2c esp_driver_spi esp_adc esp_lcd esp_driver_gpio esp_driver_ledc)
target_compile_features(${COMPONENT_LIB} PUBLIC cxx_std_20)
target_sources(${COMPONENT_LIB} PRIVATE "${LIVE}/menu_service.cpp")
target_add_binary_data(${COMPONENT_LIB} "${CMAKE_CURRENT_LIST_DIR}/../../../scripts/passport_menu.js" TEXT)
target_sources(${COMPONENT_LIB} PRIVATE "workbuddy_link.cpp" "recording_wifi.cpp" "tool_tasks.cpp" "wifi_portal.cpp" "native_services.cpp" "macro_services.cpp" "crash_trace.cpp" "nothrow_alloc.cpp" "pcm_playback.cpp" "ble_companion.cpp" "ble_slides.cpp" "${SUITE}/home_ui.cpp" "${SUITE}/status_bar.cpp" "${SUITE}/identity.cpp")
# NetEase Cloud Music protocol layer, adapted from passport-os (MIT License).
target_sources(${COMPONENT_LIB} PRIVATE "netease_service.cpp" "netease/netease_api.cc" "netease/netease_json.cc" "netease/netease_lyrics.cc")
# 喜马拉雅 (own app, independent of 播客): PC-client v3 track page + AES-encrypted MP3_64 CDN link.
target_sources(${COMPONENT_LIB} PRIVATE "ximalaya_service.cpp" "ximalaya/ximalaya_api.cc")
target_link_libraries(${COMPONENT_LIB} INTERFACE "-Wl,--wrap=esp_panic_handler")
# 语音唤醒's model, built into the app by tool_tasks.cpp (.incbin).
idf_build_get_property(PYTHON PYTHON)
set(SR_MODEL "${CMAKE_CURRENT_LIST_DIR}/../components/espressif__esp-sr/model")
execute_process(COMMAND ${PYTHON} -I "${SR_MODEL}/pack_model.py" -m "${SR_MODEL}/wakenet_model" -o "${CMAKE_BINARY_DIR}/srmodels.bin" OUTPUT_QUIET COMMAND_ERROR_IS_FATAL ANY)
set_source_files_properties("tool_tasks.cpp" PROPERTIES COMPILE_OPTIONS "-Wa,-I${CMAKE_BINARY_DIR}" OBJECT_DEPENDS "${CMAKE_BINARY_DIR}/srmodels.bin")
# codec_memory.cpp replaces esp_audio_codec's weak allocators; nothing else references it, so pull it in.
target_link_libraries(${COMPONENT_LIB} INTERFACE "-Wl,-u,media_lib_module_malloc")
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Werror)
# The pages' drawing code, like LVGL itself (suite_lvgl), is built for speed.
set_source_files_properties("${SUITE}/ui.cpp" "${SUITE}/home_ui.cpp" "${SUITE}/status_bar.cpp" PROPERTIES COMPILE_OPTIONS "-O2;-Wno-format-truncation")  # -O2 sees more snprintf cuts; they are meant
target_compile_definitions(${COMPONENT_LIB} PRIVATE PASSPORT_DEVICE=1)
# DEFAULT_ENGLISH=1 scripts/build_passport_suite.sh device: English until 中文 is chosen (i18n.hpp).
if(PASSPORT_DEFAULT_ENGLISH)
  target_compile_definitions(${COMPONENT_LIB} PRIVATE PASSPORT_DEFAULT_ENGLISH=1)
endif()
# The fixed-point echo loop must share one C3 core with Opus in real time.
set_source_files_properties("${LIVE}/audio_pipe.cpp" PROPERTIES COMPILE_OPTIONS "-O2")
