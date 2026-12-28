cmake_minimum_required(VERSION 3.16)
project(omy_leader_sync_controller LANGUAGES CXX)

if(CMAKE_CXX_COMPILER_ID MATCHES "(GNU|Clang)")
  add_compile_options(-Wall -Wextra -Wpedantic -Werror=unused-but-set-variable
                      -Werror=return-type -Werror=shadow -Werror=format -Werror=range-loop-construct
                      -Werror=missing-braces)
endif()

set(THIS_PACKAGE_INCLUDE_DEPENDS
  angles
  control_msgs
  control_toolbox
  controller_interface
  generate_parameter_library
  hardware_interface
  pluginlib
  rclcpp
  rclcpp_lifecycle
  realtime_tools
  rsl
  sensor_msgs
  std_msgs
  tl_expected
  urdf
  kdl_parser
  orocos_kdl
)

find_package(ament_cmake REQUIRED)
find_package(backward_ros REQUIRED)
foreach(Dependency IN ITEMS ${THIS_PACKAGE_INCLUDE_DEPENDS})
  find_package(${Dependency} REQUIRED)
endforeach()

generate_parameter_library(leader_sync_controller_parameters
  src/leader_sync_controller_parameters.yaml
)

add_library(omy_leader_sync_controller SHARED
  src/leader_sync_gravity_compensation_controller.cpp
)
target_compile_features(omy_leader_sync_controller PUBLIC cxx_std_17)
target_include_directories(omy_leader_sync_controller PUBLIC
  $<BUILD_INTERFACE:${PROJECT_SOURCE_DIR}/include>
  $<INSTALL_INTERFACE:include/omy_leader_sync_controller>
)
target_link_libraries(omy_leader_sync_controller PUBLIC
  controller_interface::controller_interface
  hardware_interface::mock_components
  pluginlib::pluginlib
  rclcpp::rclcpp
  rclcpp_lifecycle::rclcpp_lifecycle
  realtime_tools::realtime_tools
  ${backward_ros_LIBRARIES}
  ${tl_expected_LIBRARIES}
  ${urdf_LIBRARIES}
  ${kdl_parser_TARGETS}
  ${orocos_kdl_TARGETS}
  leader_sync_controller_parameters
)

target_compile_definitions(omy_leader_sync_controller PRIVATE
  "OMY_LEADER_SYNC_CONTROLLER_BUILDING_DLL"
  "_USE_MATH_DEFINES"
)
pluginlib_export_plugin_description_file(controller_interface leader_sync_controller_plugin.xml)

install(
  DIRECTORY include/
  DESTINATION include/omy_leader_sync_controller
)
install(TARGETS
    omy_leader_sync_controller
    leader_sync_controller_parameters
  EXPORT export_omy_leader_sync_controller
  RUNTIME DESTINATION bin
  ARCHIVE DESTINATION lib
  LIBRARY DESTINATION lib
)

ament_export_targets(export_omy_leader_sync_controller HAS_LIBRARY_TARGET)
ament_export_dependencies(${THIS_PACKAGE_INCLUDE_DEPENDS})
ament_package()
